#!/usr/bin/env python3

import curses
import psutil
import subprocess
import time
import os
from collections import defaultdict, deque
import argparse
import shlex
import re

SHELLS = ('bash', 'sh', 'zsh', 'fish', 'dash', 'ksh', 'csh', 'tcsh')

def get_tmux_info():
    sessions = defaultdict(lambda: defaultdict(list))
    try:
        # The window name goes last because it may contain ':'.
        tmux_output = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", "#{session_name}:#{window_index}:#{pane_index}:#{pane_pid}:#{window_name}"],
            capture_output=True, text=True, check=True
        ).stdout

        for line in tmux_output.splitlines():
            session, window_index, pane_index, pane_pid, window_name = line.split(':', 4)
            sessions[session][f"{window_index}:{window_name}"].append((pane_index, pane_pid))

    except subprocess.CalledProcessError:
        pass

    return sessions

def get_process_tree(pid):
    try:
        process = psutil.Process(int(pid))
        return process.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return []

def is_idle_shell(argv):
    # A login shell reports itself as "-bash" or "-zsh".
    name = os.path.basename(argv[0]).lstrip('-')
    return name in SHELLS and all(arg.startswith('-') for arg in argv[1:])

def get_actual_command(pid, skip_pid=None):
    try:
        process = psutil.Process(int(pid))
        children = process.children(recursive=True)

        # The newest descendant first, then the pane's own process.
        for candidate in children[-1:] + [process]:
            if candidate.pid == skip_pid:
                continue
            argv = candidate.cmdline()
            if argv and not is_idle_shell(argv):
                return argv

        return None
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None

def get_process_table():
    """Parent, process group and the terminal's foreground group, for every process."""
    try:
        output = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,tpgid="],
            capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return {}

    table = {}
    for line in output.splitlines():
        pid, ppid, pgid, tpgid = map(int, line.split())
        table[pid] = (ppid, pgid, tpgid)
    return table

def read_command(pid):
    try:
        argv = psutil.Process(pid).cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return []

    # A program that renamed itself (npm does) reports the whole line as one
    # string, sometimes followed by empty ones.
    if argv and ' ' in argv[0] and not any(argv[1:]) and not os.path.exists(argv[0]):
        return argv[0].split()
    return argv

def get_pane_job(pane_pid, processes, skip_pid=None):
    """What to type to restart the pane's foreground job.

    Returns (commands, folder). Several commands form a pipeline. The folder is
    that of the shell which started the job, or None to use the pane's."""
    pane_pid = int(pane_pid)
    if pane_pid not in processes:
        # No process list from ps: fall back to the newest descendant.
        argv = get_actual_command(pane_pid, skip_pid)
        return ([argv] if argv else []), None

    foreground = processes[pane_pid][2]
    members = {pid for pid, (_, group, _) in processes.items() if group == foreground}
    if skip_pid in members:
        return [], None

    # What the shell started, not the helpers those programs started in turn.
    started = sorted(pid for pid in members if processes[pid][0] not in members)
    commands = [read_command(pid) for pid in started]
    # An idle shell here is a prompt, a loop or a subshell: nothing to retype.
    if not commands or not all(argv and not is_idle_shell(argv) for argv in commands):
        return [], None

    folder = None
    parent = processes[started[0]][0]
    if started[0] != pane_pid and is_idle_shell(read_command(parent) or ['?']):
        # A script may have changed folder; start it where it was started.
        try:
            folder = psutil.Process(parent).cwd()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return commands, folder

def shell_quote(argument):
    """Quote an argument for typing at a shell prompt."""
    if argument.startswith('='):
        # zsh would replace a leading '=' with the path of a command.
        return "'" + argument.replace("'", "'\"'\"'") + "'"
    return shlex.quote(argument)

def tmux_arg(value, is_format=False):
    """Quote a value so that both the shell and tmux take it literally."""
    if is_format:
        # tmux expands "#..." in names and start directories.
        value = value.replace('#', '##')
    if value.endswith(';'):
        # tmux reads a trailing ';' as the end of the command.
        value = value[:-1] + '\\;'
    return shlex.quote(value)

def get_pane_details():
    """What backup needs to know about each pane, keyed by the pane's process id."""
    # The path goes last because it may contain ':'.
    fields = ["pane_pid", "window_width", "window_height", "window_active", "pane_active", "window_layout", "pane_current_path"]
    output = subprocess.run(
        ["tmux", "list-panes", "-a", "-F", ":".join(f"#{{{field}}}" for field in fields)],
        capture_output=True, text=True
    ).stdout

    details = {}
    for line in output.splitlines():
        parts = line.split(':', len(fields) - 1)
        if len(parts) == len(fields):
            details[parts[0]] = dict(zip(fields, parts))
    return details

def session_script(session, windows, details, processes, skip_pid=None):
    """Shell commands that recreate one session, unless it already exists."""
    # tmux 3.3a stores "\\" as "\\\\" and "$name" as "\\$name", and would escape
    # them a second time, so create the session with the escaping undone.
    typed_name = re.sub(r'\\([\\$])', r'\1', session)
    lines = [
        # Compare whole names: tmux reads a target starting with "$" as an id.
        f"if tmux -u list-sessions -F '#{{session_name}}' 2>/dev/null | grep -Fxq -- {shlex.quote(session)}; then",
        f"echo {shlex.quote(f'Skipping session {session}: it already exists')} >&2",
        "else",
        "(",
        "set -e",
    ]
    select_window = False

    for window_number, (window_key, panes) in enumerate(windows.items()):
        window_index, window_name = window_key.split(':', 1)
        target = f'"$session:{window_index}"'

        for pane_number, (pane_index, pid) in enumerate(panes):
            if window_number == 0 and pane_number == 0:
                create = f"tmux new-session -d -s {tmux_arg(typed_name, True)} -n {tmux_arg(window_name, True)}"
            elif pane_number == 0:
                create = f"tmux new-window -d -t {target} -n {tmux_arg(window_name, True)}"
            else:
                create = 'tmux split-window -d -t "$pane"'

            info = details.get(pid, {})
            commands, folder = get_pane_job(pid, processes, skip_pid)
            path = folder or info.get('pane_current_path')
            if path:
                create += f" -c {tmux_arg(path, True)}"
            if window_number == 0 and pane_number == 0 and info:
                # Detached sessions are 80x24 unless told otherwise.
                create += f" -x {info['window_width']} -y {info['window_height']}"

            # Target new panes by id, so base-index settings do not matter.
            lines.append(f"pane=$({create} -P -F '#{{pane_id}}')")

            if window_number == 0 and pane_number == 0:
                lines.append('session=$(tmux display-message -p -t "$pane" \'#{session_id}\')')
                if typed_name != session:
                    # A tmux that does not escape names needs the stored one.
                    lines.append(f'[ "$(tmux -u display-message -p -t "$pane" \'#{{session_name}}\')" = {shlex.quote(session)} ] || tmux rename-session -t "$session" -- {tmux_arg(session, True)}')
                # The first window lands on base-index, which may differ.
                lines.append(f'[ "$(tmux display-message -p -t "$pane" \'#{{window_index}}\')" = {window_index} ] || tmux move-window -d -s "$pane" -t {target}')
            if pane_number > 0:
                # Keep room for the next split.
                lines.append('tmux select-layout -t "$pane" tiled >/dev/null')
            if info.get('pane_active') == '1':
                if len(panes) > 1:
                    lines.append('active=$pane')
                if len(windows) > 1 and info['window_active'] == '1':
                    lines.append('current=$pane')
                    select_window = True

            if commands:
                typed = ' | '.join(' '.join(map(shell_quote, argv)) for argv in commands)
                # A typed tab would trigger completion; Ctrl-V makes it plain text.
                typed = typed.replace('\t', '\x16\t')
                lines.append(f'tmux send-keys -t "$pane" -l -- {tmux_arg(typed)}')
                lines.append('tmux send-keys -t "$pane" Enter')

        if len(panes) > 1 and info:
            # If tmux rejects the saved layout, the panes stay tiled.
            lines.append(f'tmux select-layout -t "$pane" {shlex.quote(info["window_layout"])} >/dev/null 2>&1 || true')
            lines.append('tmux select-pane -t "$active"')

    if select_window:
        lines.append('tmux select-window -t "$current"')
    lines += [")", "[ $? -eq 0 ] || status=1", "fi", ""]
    return "\n".join(lines) + "\n"

class ProcessInfo:
    def __init__(self, process):
        self.process = process
        self.cpu_history = deque(maxlen=20)
        self.mem_history = deque(maxlen=20)
        self.update()

    def update(self):
        try:
            with self.process.oneshot():
                self.pid = self.process.pid
                self.ppid = self.process.ppid()
                self.username = self.process.username()[:8]
                cpu_percent = self.process.cpu_percent()
                mem_percent = self.process.memory_percent()
                self.cpu_history.append(cpu_percent)
                self.mem_history.append(mem_percent)
                self.create_time = time.strftime("%H:%M:%S", time.localtime(self.process.create_time()))
                self.cmdline = self.process.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    def get_cpu_graph(self):
        return self._get_graph(self.cpu_history)

    def get_mem_graph(self):
        return self._get_graph(self.mem_history)

    def _get_graph(self, data):
        if not data:
            return " " * 10
        max_value = max(max(data), 0.1)  # Avoid division by zero
        graph_chars = "▁▂▃▄▅▆▇"
        graph = ""
        for value in data:
            height = min(int((value / max_value) * (len(graph_chars) - 1)), len(graph_chars) - 1)
            graph += graph_chars[height]
        return graph.ljust(10)


class TmuxTop:
    def __init__(self, stdscr):
        self.stdscr = stdscr
        if stdscr:
            curses.curs_set(0)
            self.stdscr.timeout(1000)
            self.setup_colors()
        self.scroll_position = 0
        self.sessions = {}
        self.process_cache = {}
        self.last_update = 0
        self.update_interval = 2  # Update every 2 seconds

    def setup_colors(self):
        curses.start_color()
        curses.use_default_colors()

        curses.init_pair(1, curses.COLOR_WHITE, curses.COLOR_BLACK)  # Default
        curses.init_pair(2, curses.COLOR_CYAN, curses.COLOR_BLACK)   # Header
        curses.init_pair(3, curses.COLOR_GREEN, curses.COLOR_BLACK)  # Good status
        curses.init_pair(4, curses.COLOR_YELLOW, curses.COLOR_BLACK) # Warning status
        curses.init_pair(5, curses.COLOR_RED, curses.COLOR_BLACK)    # Critical status
        curses.init_pair(6, curses.COLOR_BLUE, curses.COLOR_BLACK)   # Info

    def update_data(self):
        current_time = time.time()
        if current_time - self.last_update >= self.update_interval:
            self.sessions = get_tmux_info()
            new_cache = {}
            for session in self.sessions.values():
                for window in session.values():
                    for _, pid in window:
                        processes = get_process_tree(pid)
                        for process in processes:
                            if process.pid in self.process_cache:
                                self.process_cache[process.pid].update()
                                new_cache[process.pid] = self.process_cache[process.pid]
                            else:
                                new_cache[process.pid] = ProcessInfo(process)
            self.process_cache = new_cache
            self.last_update = current_time

    def draw_screen(self):
        if not self.stdscr:
            return

        self.stdscr.erase()
        height, width = self.stdscr.getmaxyx()

        # Draw header
        header = " TmuxTop | Press 'q' to quit | 'b' to backup | 'r' to restore | Up/Down to scroll "
        self.stdscr.attron(curses.color_pair(2) | curses.A_BOLD)
        self.stdscr.addstr(0, 0, header.center(width))
        self.stdscr.attroff(curses.color_pair(2) | curses.A_BOLD)

        # Draw column headers
        headers = ["PID", "PPID", "USER", "CPU%", "MEM%", "CPU", "MEM", "TIME", "COMMAND"]
        header_str = "{:<7} {:<7} {:<8} {:>5} {:>5} {:<10} {:<10} {:<8} {:<}".format(*headers)
        self.stdscr.attron(curses.color_pair(6) | curses.A_BOLD)
        self.stdscr.addstr(2, 0, header_str)
        self.stdscr.attroff(curses.color_pair(6) | curses.A_BOLD)

        line = 3
        for session_name, windows in self.sessions.items():
            if line - self.scroll_position >= height:
                break
            if line >= self.scroll_position:
                self.stdscr.attron(curses.color_pair(2) | curses.A_BOLD)
                self.stdscr.addstr(line - self.scroll_position, 0, f"Session: {session_name}")
                self.stdscr.attroff(curses.color_pair(2) | curses.A_BOLD)
            line += 1

            for window_name, panes in windows.items():
                if line - self.scroll_position >= height:
                    break
                if line >= self.scroll_position:
                    self.stdscr.attron(curses.color_pair(6))
                    self.stdscr.addstr(line - self.scroll_position, 2, f"Window: {window_name}")
                    self.stdscr.attroff(curses.color_pair(6))
                line += 1

                for pane_index, pid in panes:
                    if line - self.scroll_position >= height:
                        break
                    if line >= self.scroll_position:
                        self.stdscr.addstr(line - self.scroll_position, 4, f"Pane {pane_index}:")
                    line += 1

                    actual_cmd = get_actual_command(pid)
                    if actual_cmd:
                        cmd_str = ' '.join(actual_cmd)
                        if line - self.scroll_position >= height:
                            break
                        if line >= self.scroll_position:
                            self.stdscr.addnstr(line - self.scroll_position, 6, cmd_str, width - 7)
                        line += 1

                    processes = get_process_tree(pid)
                    for process in processes:
                        info = self.process_cache.get(process.pid)
                        if info:
                            cpu_percent = info.cpu_history[-1] if info.cpu_history else 0
                            mem_percent = info.mem_history[-1] if info.mem_history else 0
                            process_str = f"{info.pid:<7} {info.ppid:<7} {info.username:<8} {cpu_percent:5.1f} {mem_percent:5.1f}"
                            if line - self.scroll_position >= height:
                                break
                            if line >= self.scroll_position:
                                self.stdscr.addnstr(line - self.scroll_position, 6, process_str, width - 7)
                                cpu_graph = info.get_cpu_graph()
                                mem_graph = info.get_mem_graph()
                                cpu_color = 3 if cpu_percent < 50 else (4 if cpu_percent < 80 else 5)
                                mem_color = 3 if mem_percent < 50 else (4 if mem_percent < 80 else 5)
                                self.stdscr.addnstr(line - self.scroll_position, len(process_str) + 6, cpu_graph, 10, curses.color_pair(cpu_color))
                                self.stdscr.addnstr(line - self.scroll_position, len(process_str) + 17, mem_graph, 10, curses.color_pair(mem_color))
                                self.stdscr.addnstr(line - self.scroll_position, len(process_str) + 28, f"{info.create_time:>8} {' '.join(info.cmdline)}", width - len(process_str) - 33)
                            line += 1

                line += 1

        self.stdscr.refresh()

    def backup_sessions(self):
        # Read fresh: --backup never runs the screen's update loop.
        sessions = get_tmux_info()
        if not sessions:
            if self.stdscr:
                self.stdscr.addstr(0, 0, "No tmux sessions to backup", curses.A_REVERSE)
                self.stdscr.refresh()
                time.sleep(2)
            else:
                print("No tmux sessions to backup")
            return

        # Run from the command line, do not save the backup command itself.
        skip_pid = None if self.stdscr else os.getpid()

        backup_file = f"tmux_backup_{int(time.time())}.sh"
        with open(backup_file, "w") as f:
            f.write("#!/bin/bash\n\n")
            f.write("# Tmux session backup created by TmuxTop\n\n")
            f.write("status=0\n\n")

            details = get_pane_details()
            processes = get_process_table()
            for session_name, windows in sessions.items():
                f.write(session_script(session_name, windows, details, processes, skip_pid))

            f.write("exit $status\n")

        os.chmod(backup_file, 0o755)
        if self.stdscr:
            self.stdscr.addstr(0, 0, f"Sessions backed up to {backup_file}", curses.A_REVERSE)
            self.stdscr.refresh()
            time.sleep(2)
        else:
            print(f"Sessions backed up to {backup_file}")

    def restore_sessions(self):
        backup_files = [f for f in os.listdir() if f.startswith("tmux_backup_") and f.endswith(".sh")]
        if not backup_files:
            if self.stdscr:
                self.stdscr.addstr(0, 0, "No backup files found", curses.A_REVERSE)
                self.stdscr.refresh()
                time.sleep(2)
            else:
                print("No backup files found")
            return

        latest_backup = max(backup_files, key=os.path.getctime)
        try:
            result = subprocess.run(["bash", latest_backup], check=True, capture_output=True, text=True)
            skipped = result.stderr.count("Skipping session ")
            note = f" ({skipped} already running, left alone)" if skipped else ""
            if self.stdscr:
                self.stdscr.addstr(0, 0, f"Sessions restored from {latest_backup}{note}", curses.A_REVERSE)
            else:
                print(result.stderr, end="")
                print(f"Sessions restored from {latest_backup}{note}")
        except subprocess.CalledProcessError as error:
            if self.stdscr:
                self.stdscr.addstr(0, 0, f"Failed to restore sessions from {latest_backup}", curses.A_REVERSE)
            else:
                print(error.stderr, end="")
                print(f"Failed to restore sessions from {latest_backup}")

        if self.stdscr:
            self.stdscr.refresh()
            time.sleep(2)

    def run(self):
        while True:
            self.update_data()
            self.draw_screen()

            # Handle key presses
            key = self.stdscr.getch()
            if key == ord('q'):
                break
            elif key == ord('b'):
                self.backup_sessions()
            elif key == ord('r'):
                self.restore_sessions()
            elif key == curses.KEY_UP and self.scroll_position > 0:
                self.scroll_position -= 1
            elif key == curses.KEY_DOWN:
                self.scroll_position += 1

def main(stdscr):
    TmuxTop(stdscr).run()

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TmuxTop - Tmux Process Monitor")
    parser.add_argument("--backup", action="store_true", help="Backup tmux sessions")
    parser.add_argument("--restore", action="store_true", help="Restore tmux sessions")
    args = parser.parse_args()

    if args.backup:
        TmuxTop(None).backup_sessions()
    elif args.restore:
        TmuxTop(None).restore_sessions()
    else:
        curses.wrapper(main)
