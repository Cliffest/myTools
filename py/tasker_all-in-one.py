"""
python tasker_all-in-one.py <tasker_id> <mode> [args ...] [--monitor [PORT]]

A queue-based task runner with crash-resilient locking, interruptible tasks,
optional pause-on-fail behavior, and an optional web monitor.

Email notifications are delegated to the external script `~/my/auto_email.py`.

You should NOT manually change the files under ~/my/.tasker/ directory:
* Do NOT manually MODIFY the tasker file 'tasker.<id>.json'
* Do NOT manually REMOVE the run file '.tasker.<id>.run'
* Do NOT manually REMOVE the lock file '.tasker.<id>.lock'

Companion files:
* `auto_email.py`         — external email script (`~/my/auto_email.py`)
* `tasker_monitor.html`   — UI for the optional web monitor
"""
# ------ global variables ------ #

from pathlib import Path

LOG_LEVEL = "INFO"
CWD_PATH = Path.cwd()
SEND_EMAIL = True
EMAIL_SCRIPT = "~/my/auto_email.py"
MAX_SUBJECT_LENGTH = 50

# Interrupt escalation timing (seconds)
INTERRUPT_STAGE_TIMEOUT = 60
# Default monitor port
DEFAULT_MONITOR_PORT = 7788

# ----------- import ----------- #

import argparse
import datetime
import functools
import http.server
import json
import logging
import os
import re
import shutil
import signal
import socketserver
import subprocess
import sys
import textwrap
import threading
import time
import urllib.parse
from typing import List, Optional, Tuple

# -------------------------- auto_email -------------------------- #

def send_email(subject: str, content: str, content_type: str = "html",
               footer: Optional[str] = None) -> bool:
    """
    Delegate sending to the external script ~/my/auto_email.py.
    Returns True on success, False otherwise.
    """
    if not SEND_EMAIL:
        return False
    script = os.path.expanduser(EMAIL_SCRIPT)
    if not os.path.exists(script):
        try:
            logger.logger.error(f"Email script not found: {script}")
        except Exception:
            pass
        return False
    full_subject = subject if len(subject) <= MAX_SUBJECT_LENGTH else subject[:MAX_SUBJECT_LENGTH-1] + "…"
    cmd = [sys.executable, script, full_subject, content,
           "--content-type", content_type]
    if footer:
        cmd.extend(["--footer", footer])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode == 0:
            return True
        try:
            logger.logger.error(f"auto_email.py failed (code {result.returncode}): "
                                f"{result.stderr.strip() or result.stdout.strip()}")
        except Exception:
            pass
        return False
    except Exception as e:
        try:
            logger.logger.error(f"Failed to invoke auto_email.py: {e}")
        except Exception:
            pass
        return False

# ---------------------------- logger ---------------------------- #

def format_message(message: str, width=80,
                   indent_width=2, first_line_width: int=None) -> str:
    """ 
    message: Should NOT have any 'Enter'. 
    The return do NOT include an 'Enter' at the end.
    """
    message, first_line_width = str(message).replace("\n", ""), first_line_width or width
    if len(message) <= first_line_width: 
        return message
    
    if message[first_line_width] != ' ':
        # Find the last space before the first line width to avoid breaking words
        last_space = message.rfind(' ', 0, first_line_width)
        if last_space != -1:
            first_line_width = last_space + 1
    
    first_line = message[:first_line_width]
    remaining = message[first_line_width:]
    
    result, indent = first_line, " " * indent_width
    for line in textwrap.wrap(remaining, width = width-len(indent)):
        result += '\n' + indent + line
    return result

class LogDivider:
    def __init__(self, log_file: str, width=80, file_only=False):
        self.log_file = log_file
        self.width = width
        self.file_only = file_only

    def _write(self, message: str, console_only: bool = False):
        if not console_only:
            with open(self.log_file, "a") as f:
                f.write(message)
        if not self.file_only:
            print(message, end="")

    def write(self, message: str, end="\n", console_only: bool = False):
        """
        Write a message to the log file and print it to the console.
        The message will be formatted to fit within the specified width.
        Pass console_only=True to skip writing to the log file (useful for ls/la output).

        :param message: should **NOT** have any 'Enter'.
        """
        formatted = format_message(message, self.width, indent_width=2)
        if not console_only:
            with open(self.log_file, "a") as f:
                f.write(formatted + end)
        if not self.file_only:
            print(formatted, end=end)

    def blank(self, console_only: bool = False):
        """
        Single line - A blank line.
        """
        self._write("\n", console_only=console_only)

    def _line(self, char: str, console_only: bool = False):
        """
        Single line - A line filled with `char` characters.
        """
        self._write(char[0] * self.width + "\n", console_only=console_only)

    def _word_line(self, word: str, char: str, console_only: bool = False) -> str:
        """
        Single line - Centralize the word and fill the line with `char` characters.
        """
        self._write(f" {word} ".center(self.width, char[0]) + "\n", console_only=console_only)

    def line(self, console_only: bool = False):
        self._line("-", console_only=console_only)

    def dline(self, console_only: bool = False):
        self._line("=", console_only=console_only)

    def word_line(self, word: str, console_only: bool = False):
        self._word_line(word, "-", console_only=console_only)

# ANSI color codes (8-color, broadly compatible)
ANSI_RESET = "\033[0m"
ANSI_DIM = "\033[2m"
ANSI_BOLD = "\033[1m"
LEVEL_COLORS = {
    "DEBUG":    "\033[36m",        # cyan
    "INFO":     "\033[32m",        # green
    "WARNING":  "\033[33m",        # yellow
    "ERROR":    "\033[31m",        # red
    "CRITICAL": "\033[1;37;41m",   # bold white on red
}

def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)

class WrappingFormatter(logging.Formatter):
    def __init__(self, fmt, datefmt=None, width=80, start_from=30, colored=False):
        super().__init__(fmt, datefmt)
        self.width = width
        self.start_from = start_from
        self.colored = colored

    def format(self, record):
        # Get the formatted message using the parent formatter
        formatted = super().format(record)

        # Split into prefix (everything before the message) and the actual message
        parts = formatted.split(' | ', 1)
        if len(parts) != 2:
            return formatted  # Fallback if format doesn't match expected pattern

        prefix, message = parts
        prefix_with_separator = prefix + ' | '

        # Calculate available width for the first line (actual prefix length)
        first_line_width = self.width - len(prefix_with_separator)
        # Calculate available width for continuation lines (considering start_from indentation)
        continuation_width = self.width - self.start_from

        if first_line_width <= 0 or continuation_width <= 0:
            return formatted  # Not enough space for wrapping

        body = prefix_with_separator + format_message(
            message, width=self.width,
            indent_width=self.start_from,
            first_line_width=first_line_width
        )
        if not self.colored:
            return body
        color = LEVEL_COLORS.get(record.levelname, "")
        if not color:
            return body
        # Color the level token at start of the prefix and dim the timestamp
        return _colorize_log_line(body, record.levelname, color)

def _colorize_log_line(line: str, levelname: str, color: str) -> str:
    # The format places the levelname first (left-padded to 8 chars).
    if not line.startswith(levelname):
        return line
    # Wrap level token in color, dim the timestamp portion before ' | '
    head, sep, tail = line.partition(' | ')
    # head looks like: "INFO     06-08,12:34:56.789"
    pieces = head.split(None, 1)
    if len(pieces) == 2:
        level_tok, rest = pieces
        head = f"{color}{ANSI_BOLD}{level_tok}{ANSI_RESET} {ANSI_DIM}{rest}{ANSI_RESET}"
    else:
        head = f"{color}{ANSI_BOLD}{head}{ANSI_RESET}"
    return f"{head}{sep}{tail}"

class _StripAnsiFileHandler(logging.FileHandler):
    """File handler that strips ANSI escape codes before writing."""
    def emit(self, record):
        try:
            msg = self.format(record)
            stream = self.stream
            stream.write(_strip_ansi(msg) + self.terminator)
            self.flush()
        except Exception:
            self.handleError(record)

def get_logger(name: str, datefmt="%m-%d,%H:%M:%S", level=logging.INFO,
               width=80, start_from=30, file_only=False) -> Tuple[logging.Logger, LogDivider]:
    """
    Get a logger by a specified name.
    return: logger & divider (log_divider)
    """
    log_divider = LogDivider(name + ".log", width, file_only=file_only)

    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    for h in list(logger.handlers):  # Clear old handlers
        logger.removeHandler(h)

    file_formatter = WrappingFormatter(
        fmt="%(levelname)-8s %(asctime)s.%(msecs)03d | %(message)s",
        datefmt=datefmt, width=width, start_from=start_from, colored=False,
    )

    file_handler = _StripAnsiFileHandler(log_divider.log_file, mode="a", encoding="utf-8")
    file_handler.setLevel(level)
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    if not file_only:
        console_formatter = WrappingFormatter(
            fmt="%(levelname)-8s %(asctime)s.%(msecs)03d | %(message)s",
            datefmt=datefmt, width=width, start_from=start_from,
            colored=sys.stdout.isatty(),
        )
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(level)
        console_handler.setFormatter(console_formatter)
        logger.addHandler(console_handler)

    return logger, log_divider

class Logger:
    """
    MAKE SURE the logger message does **NOT** have any **'Enter'** characters.
    """
    def __init__(self, name: str, datefmt="%m-%d,%H:%M:%S", level=logging.INFO,
                       width=80, start_from=30, file_only=False):
        assert level in [
                logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL,
                "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"
            ], f"Invalid logger level: {level}"
        self.logger, self.divider = get_logger(name, datefmt, level, width, start_from, file_only=file_only)

# ---------------------------- tasker ---------------------------- #

def _pid_alive(pid: int) -> bool:
    """Return True if the given PID is alive on this machine."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we can't signal it; treat as alive.
        return True
    except OSError:
        return False
    return True

def _read_lock_owner() -> Optional[int]:
    """Return PID of the lock owner, or None if not parsable."""
    try:
        text = lock_file.read_text().strip()
        return int(text)
    except (FileNotFoundError, ValueError, OSError):
        return None

def _take_stale_lock_if_needed() -> bool:
    """
    If the lock file exists but its owner PID is dead, remove it.
    Returns True if a stale lock was reclaimed.
    """
    if not lock_file.exists():
        return False
    pid = _read_lock_owner()
    if pid is None or not _pid_alive(pid):
        try:
            lock_file.unlink()
            try:
                logger.logger.warning(f"Removed stale lock file (owner pid={pid}).")
            except Exception:
                pass
            return True
        except FileNotFoundError:
            return True
        except Exception as e:
            try:
                logger.logger.error(f"Failed to remove stale lock: {e}")
            except Exception:
                pass
    return False

def lock() -> bool:
    """
    Try to acquire the lock atomically. Writes our PID into the lock file.
    Returns False if a live process owns it. Reclaims stale locks automatically.
    """
    # Atomic create-exclusive
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        # Either a live owner or a stale lock from a crash
        if _take_stale_lock_if_needed():
            return lock()  # retry once after reclaiming
        return False
    except OSError as e:
        try:
            logger.logger.error(f"Lock open error: {e}")
        except Exception:
            pass
        return False
    try:
        os.write(fd, str(os.getpid()).encode())
    finally:
        os.close(fd)
    return True

def check_lock() -> bool:
    """Return True iff a *live* lock owner exists."""
    if not lock_file.exists():
        return False
    pid = _read_lock_owner()
    if pid is None or not _pid_alive(pid):
        # Stale; clear it so callers don't busy-wait
        _take_stale_lock_if_needed()
        return False
    return True

def unlock():
    if not lock_file.exists():
        logger.logger.warning("Failed to unlock - lock file not exists.")
        return
    pid = _read_lock_owner()
    if pid not in (None, os.getpid()):
        logger.logger.warning(f"Lock owned by pid={pid}, not us; skip unlock.")
        return
    try:
        lock_file.unlink()
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.logger.error(f"Failed to unlock: {e}")

def synchronized(level="positive"):
    """
    Decorator factory that returns a decorator which
    level is positive: lock the function while running;
             negative: wait for the lock to be released before running.
    """
    assert level in ["positive", "negative"]
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            while not lock() if level == "positive" else check_lock():
                time.sleep(1)  # Wait for the lock to be released
            try:
                result = func(*args, **kwargs)
            finally:
                if level == "positive":
                    unlock()
            return result
        return wrapper
    return decorator

def load_tasks() -> dict:
    """ **Should be wrapped with lock**. Return 'failure' on error. """
    try:
        with open(tasker_file, 'r') as f:
            tasks = json.load(f)
        return tasks
    except FileNotFoundError:
        logger.logger.warning(f"Tasks file not found. Creating a new one.")
        with open(tasker_file, 'w') as f:
            json.dump({}, f)
        return {}
    
    except Exception as e:
        logger.logger.error(f"Error loading tasks: {e}")
        return "failure"
    except KeyboardInterrupt:
        logger.logger.info("Keyboard interrupt received while loading tasks.")
        return "failure"
    finally: pass

class Task:
    def __init__(self, task_id: int, work_dir: str, command: str, status: str):
        self.task_id: int = task_id
        self.work_dir: str = work_dir
        self.command: str = command
        self.status: str = status
        # Live process handle, set during run()
        self.proc: Optional[subprocess.Popen] = None
        assert self.status in ["pending", "running", "completed", "failed"], "Invalid status"

    @synchronized()
    def save(self, require: str):
        try:
            tasks = load_tasks()
            if not isinstance(tasks, dict) or not require in ["pending", "running"]:
                raise ValueError("")
            found = False
            for k, v in tasks.items():  # First task whose content is same with the current task
                if v["cmd"] == self.command and v["wd"] == self.work_dir and v["status"] == require:
                    tasks[k]["status"], found = self.status, True
                    break
            if not found:  # If not found, add a new task
                task_id: int = len(tasks) + 1
                while str(task_id) in tasks:  # Find a new task ID
                    task_id += 1
                tasks[str(task_id)] = {
                    "wd": self.work_dir,
                    "cmd": self.command,
                    "status": self.status
                }
            shutil.copy(str(tasker_file), str(tasker_file) + ".copy")
            with open(tasker_file, 'w') as f:
                json.dump(tasks, f, indent=4)

        except Exception as e:
            logger.logger.error(f"Error saving task `{self.command}`: {e}. "
                                "This may cause fatal error. Please check.")
        except KeyboardInterrupt:
            logger.logger.error(f"Keyboard interrupt received while saving task `{self.command}`. "
                                "This may cause fatal error. Please check.")

    def _wait_with_interrupt_check(self, poll_interval: float = 0.5) -> int:
        """
        Wait for self.proc to terminate, while watching the interrupt file.
        Escalation plan:
            1) interrupt file appears -> SIGINT
            2) wait INTERRUPT_STAGE_TIMEOUT seconds -> two more SIGINTs
            3) wait INTERRUPT_STAGE_TIMEOUT seconds -> SIGKILL
        Returns the process exit code.
        """
        stage = 0
        stage_started_at = None
        while True:
            ret = self.proc.poll()
            if ret is not None:
                return ret

            interrupt_requested = interrupt_file.exists() if interrupt_file else False
            if interrupt_requested or stage > 0:
                now = time.time()
                if stage == 0 and interrupt_requested:
                    logger.logger.warning(f"[INTERRUPT] Stage 1: SIGINT to task {self.task_id}.")
                    self._send_signal_to_process_group(signal.SIGINT)
                    stage = 1
                    stage_started_at = now
                elif stage == 1 and (now - stage_started_at) >= INTERRUPT_STAGE_TIMEOUT:
                    logger.logger.warning(f"[INTERRUPT] Stage 2: double SIGINT to task {self.task_id}.")
                    self._send_signal_to_process_group(signal.SIGINT)
                    time.sleep(0.2)
                    self._send_signal_to_process_group(signal.SIGINT)
                    stage = 2
                    stage_started_at = now
                elif stage == 2 and (now - stage_started_at) >= INTERRUPT_STAGE_TIMEOUT:
                    logger.logger.error(f"[INTERRUPT] Stage 3: SIGKILL to task {self.task_id}.")
                    self._send_signal_to_process_group(signal.SIGKILL)
                    stage = 3
                    stage_started_at = now
                elif stage == 3 and (now - stage_started_at) >= 5:
                    # Already killed; just wait for OS to reap
                    pass
            time.sleep(poll_interval)

    def _send_signal_to_process_group(self, sig: int):
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            # On POSIX, we started with start_new_session=True, so we can target the group
            os.killpg(os.getpgid(self.proc.pid), sig)
        except (ProcessLookupError, PermissionError):
            try:
                self.proc.send_signal(sig)
            except Exception:
                pass
        except Exception as e:
            logger.logger.error(f"Failed to send signal {sig} to task {self.task_id}: {e}")

    def run(self):
        """
        Run the task command in its work directory.
        """
        if not self.status == "pending":
            logger.logger.warning(f"Task {self.task_id} is not pending: {self.status}")
            return

        if not Path(self.work_dir).exists():  # Ensure the work directory exists
            self.status = "failed"
            logger.logger.error(f"Task {self.task_id} failed - work directory '{self.work_dir}' does not exist.")
            self.save(require="pending")
            return

        self.status = "running"
        logger.logger.info(f"Running task {self.task_id}: `{self.command}` in '{self.work_dir}'")
        self.save(require="pending")

        # Make this task discoverable to the monitor / interrupt logic
        try:
            current_task_file.write_text(json.dumps({
                "task_id": self.task_id,
                "command": self.command,
                "work_dir": self.work_dir,
                "started_at": time.time(),
            }))
        except Exception:
            pass

        error: object = None
        try:
            popen_kwargs = dict(cwd=self.work_dir)
            if os.name == "posix":
                popen_kwargs["start_new_session"] = True
            self.proc = subprocess.Popen(self.command, shell=True, **popen_kwargs)
            returncode = self._wait_with_interrupt_check()

            if returncode == 0:
                self.status = "completed"
            else:
                self.status = "failed"
                if interrupt_file.exists():
                    error = f"Interrupted by user (exit {returncode})"
                else:
                    error = f"Non-zero exit code {returncode}"
        except Exception as e:
            self.status = "failed"
            error = e
            logger.logger.error(f"Error running task `{self.command}`: {e}")
        except KeyboardInterrupt:
            self.status = "failed"
            error = "Keyboard interrupt"
            logger.logger.info(f"Task `{self.command}` interrupted by user.")
            # Forward to child if it is still alive
            try:
                if self.proc and self.proc.poll() is None:
                    self._send_signal_to_process_group(signal.SIGINT)
                    try:
                        self.proc.wait(timeout=INTERRUPT_STAGE_TIMEOUT)
                    except subprocess.TimeoutExpired:
                        self._send_signal_to_process_group(signal.SIGKILL)
            except Exception:
                pass
        finally:
            self.save(require="running")
            try:
                if current_task_file.exists():
                    current_task_file.unlink()
            except Exception:
                pass
            # Consume the interrupt request after a single task ends
            try:
                if interrupt_file.exists():
                    interrupt_file.unlink()
            except Exception:
                pass
            logger.logger.info(f"Task `{self.command}` finished with status: {self.status}")

            if self.status == "failed" and SEND_EMAIL:
                body = (f'<p><strong>Command:</strong> <code>{self.command}</code><br>'
                        f'<strong>Work Directory:</strong> {self.work_dir}</p>'
                        f'<p>Task end with status <span class="error">failed</span>:</p>'
                        f'<div class="note">{error}</div>')
                if send_email(f"Task {self.task_id} failed", body, content_type="html",
                              footer=f"tasker {tasker_id}"):
                    logger.logger.info("Sent email notification for failed task.")
                else:
                    logger.logger.error("Failed to send email notification for failed task.")

class Tasker:
    def __init__(self):
        self.task: Task = None
    
    @synchronized()
    def load_1st_pending_task(self) -> bool:
        """ Return 'failure' on error. """
        tasks = load_tasks()
        if not isinstance(tasks, dict): return "failure"
        
        try:
            for task_id in sorted(tasks.keys(), key=int):
                if tasks[task_id]["status"] == "pending":
                    self.task = Task(
                        task_id=int(task_id),
                        work_dir=tasks[task_id]["wd"],
                        command=tasks[task_id]["cmd"],
                        status=tasks[task_id]["status"]
                    )
                    return True
            return False  # No pending tasks found
        
        except Exception as e:
            logger.logger.error(f"Error loading pending task: {e}")
            return "failure"
        except KeyboardInterrupt:
            logger.logger.info("Keyboard interrupt received while loading pending task.")
            return "failure"
        finally: pass
    
    def run(self) -> int:
        """
        Run all pending tasks, and return the count of tasks run.
        Return 'failure' on error.
        """
        count = 0
        while True:
            if pause_file.exists():
                break  # Exit if pause

            status = self.load_1st_pending_task()

            if status == "failure" or status is None:  # Error occurred
                return "failure"
            elif not status:  # No more pending tasks
                break

            else:
                count += 1
                self.task.run()
                # Pause-on-fail mode: if task failed and the toggle file is on, auto-pause
                if self.task.status == "failed" and pause_on_fail_file.exists():
                    if not pause_file.exists():
                        try:
                            pause_file.touch(exist_ok=True)
                            logger.logger.warning(
                                f"[PAUSE-ON-FAIL] Task {self.task.task_id} failed; tasker auto-paused."
                            )
                        except Exception as e:
                            logger.logger.error(f"Failed to auto-pause after failure: {e}")
                    break
        return count

def timed_input(prompt: str, timeout: float) -> str:
    result = {"value": None}

    def _worker():
        result["value"] = input(prompt)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError
    return result["value"]

def confirm_input(prompt: str) -> str:
    try:
        return timed_input(prompt, timeout=10)
    except TimeoutError:
        print()
        return "n"
    except KeyboardInterrupt:
        print()
        return "n"

class Operator:
    def __init__(self, _tasker_id: str):
        files_dir = Path.home() / "my" / ".tasker"
        files_dir.mkdir(parents=True, exist_ok=True)

        global tasker_id, logger, tasker_file, lock_file, run_file, pause_file
        global interrupt_file, current_task_file, pause_on_fail_file
        tasker_id = _tasker_id
        logger = Logger(name=str(files_dir / f"tasker_{tasker_id}"),
                        level=LOG_LEVEL, width=80, start_from=9)
        tasker_file = files_dir / f"tasker.{tasker_id}.json"
        lock_file = files_dir / f".tasker.{tasker_id}.lock"
        run_file = files_dir / f".tasker.{tasker_id}.run"
        pause_file = files_dir / f".tasker.{tasker_id}.pause"
        interrupt_file = files_dir / f".tasker.{tasker_id}.interrupt"
        current_task_file = files_dir / f".tasker.{tasker_id}.current"
        pause_on_fail_file = files_dir / f".tasker.{tasker_id}.pause_on_fail"

        # If a previous process died holding the run file, clear stale state
        self._reap_stale_run_file()

        self.tasker = Tasker()
        self.tasks: dict = None
        self.n_tasks: int = None
        self._monitor_server = None
        self._monitor_thread = None

    def _reap_stale_run_file(self):
        """If the run file exists but its owner pid is dead, remove it."""
        if not run_file.exists():
            return
        try:
            text = run_file.read_text().strip()
            pid = int(text) if text else 0
            if pid > 0 and _pid_alive(pid):
                return  # Live owner, leave it
        except Exception:
            pass
        try:
            run_file.unlink()
            logger.logger.warning("Removed stale run file from a previous crash.")
        except Exception as e:
            logger.logger.error(f"Could not remove stale run file: {e}")
        
    def run(self, monitor_port: Optional[int] = None):
        """ Run all pending tasks. Optionally start a web monitor on monitor_port. """
        if run_file.exists():
            logger.logger.error(f"Tasker {tasker_id} is running. Exiting.")
            return
        try:
            # Atomic create with our PID, so others can detect crashes.
            try:
                fd = os.open(str(run_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
            except FileExistsError:
                logger.logger.error(f"Tasker {tasker_id} is running. Exiting.")
                return

            if monitor_port:
                self._start_monitor(monitor_port)

            flag, start_wait, max_wait = False, None, 3 * (24*(60*60))
            while True:
                # Refresh run-file mtime as a heartbeat
                try:
                    os.utime(str(run_file), None)
                except FileNotFoundError:
                    # Recreate it if a stray cleanup removed it
                    run_file.write_text(str(os.getpid()))

                n_runs = self.tasker.run()
                try:
                    if n_runs == "failure":
                        logger.logger.critical("Error running tasks. Require manual intervention.")
                        break

                    if n_runs == 0:
                        if not flag:  # First time no tasks to run
                            if pause_file.exists():
                                logger.logger.info("Tasker paused. Waiting for resume...")
                            else:
                                logger.logger.info("All tasks done. Waiting for new tasks...")
                                if SEND_EMAIL:
                                    if self.auto_lsall_email():
                                        logger.logger.info("Sent email notification for all tasks done.")
                                    else: logger.logger.error("Failed to send email notification.")
                            start_wait = time.time()
                            flag = True
                        else:
                            if start_wait is not None and time.time() - start_wait > max_wait:
                                logger.logger.info("No tasks run for a long time, exiting.")
                                break
                            else:
                                time.sleep(10)  # Wait before checking again
                    else:
                        flag = False  # Reset flag if tasks were run

                except KeyboardInterrupt:
                    logger.logger.info("Keyboard interrupt received. Exiting.")
                    break
                except Exception as e:
                    logger.logger.error(f"Unexpected error when running: {e}")
                    break
        finally:
            if self._monitor_server is not None:
                try:
                    self._monitor_server.shutdown()
                    self._monitor_server.server_close()
                except Exception:
                    pass
            if run_file.exists():
                try:
                    run_file.unlink()
                except Exception as e:
                    logger.logger.warning(f"Could not remove run file: {e}")
            else:
                logger.logger.warning("Run file not found after the run done.")

    @synchronized()
    def auto_lsall_email(self) -> bool:
        try:
            if self._load_tasks():
                body = (f"<p>Tasker <code>{tasker_id}</code> has completed all tasks.</p>"
                        f"{get_table_content(self.tasks)}")
                if send_email("All tasks done", body, content_type="html",
                              footer=f"tasker {tasker_id}"):
                    return True
                logger.logger.error("send_email returned failure.")
                return False
            else:
                logger.logger.error("Failed to load tasks. Please check the tasker file.")
                return False
        except Exception as e:
            logger.logger.error(f"Error sending e-mail: {e}")
            return False

    def _load_tasks(self) -> bool:
        """ **Should be wrapped with lock** """
        self.tasks = load_tasks()
        if not isinstance(self.tasks, dict): 
            return False
        self.n_tasks = len(self.tasks)
        return True
    
    @synchronized()
    def pause(self):
        """ Pause the tasker. """
        logger.logger.info("[USER OPERATION] Pause tasker")
        logger.divider.word_line("pause")
        try:
            if not pause_file.exists():
                pause_file.touch(exist_ok=False)
                if self._load_tasks():
                    for task_id, task_info in self.tasks.items():
                        pause_task = None
                        if task_info['status'] == 'running':
                            pause_task = [task_id, task_info['cmd']]
                            break
                    if pause_task:
                        logger.divider._write(f"Tasker will be paused after running task {pause_task[0]}:\n"
                                              f"  `{pause_task[1]}`\n"
                                              f"You can resume it with `tasker.py {tasker_id} resume` later.\n")
                    else: logger.logger.info("Tasker paused with no running tasks.")
                else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
            else: logger.logger.info("Tasker is already paused.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when pausing tasker: {e}")
        finally:
            logger.divider.word_line("pause")
    
    def resume(self):
        """ Resume the tasker. """
        try:
            if pause_file.exists():
                pause_file.unlink()
                logger.logger.info("Tasker resumed.")
            else: logger.logger.info("Tasker is not paused.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when resuming tasker: {e}")
    
    def check_valid_tasks(self) -> bool:
        """ Check if all task keys are ordered. Run after loading tasks. """
        if self.tasks is None:
            return False
        # Convert string keys to integers for comparison
        try:
            int_keys = [int(k) for k in self.tasks.keys()]
            return int_keys == list(range(1, len(self.tasks) + 1))
        except ValueError:
            return False
    
    @synchronized()
    def list(self, only_pending=True):
        """
        List all tasks.
        'only_pending' to show pending and running tasks.
        ls/la output is sent to console only — not the log file.
        """
        logger.logger.debug(f"[USER OPERATION] List all {'pending ' if only_pending else ''}tasks")
        logger.divider.word_line("list", console_only=True)
        try:
            if self._load_tasks():
                if not self.check_valid_tasks():
                    logger.logger.error(f"Task keys are not ordered. Please run `tasker.py {tasker_id} fix` to fix it.")

                elif self.n_tasks == 0 or ( only_pending and
                        sum(1 for task in self.tasks.values() if task['status'] in ['pending', 'running']) == 0 ):
                    logger.divider.write("No tasks in the queue.", console_only=True)
                else:
                    for task_id, task_info in self.tasks.items():
                        if only_pending and task_info['status'] not in ['pending', 'running']:
                            continue
                        status = task_info['status']
                        color = ""
                        if sys.stdout.isatty():
                            color = {
                                "pending":   "\033[33m",   # yellow
                                "running":   "\033[36m",   # cyan
                                "completed": "\033[32m",   # green
                                "failed":    "\033[31m",   # red
                            }.get(status, "")
                        reset = ANSI_RESET if color else ""
                        logger.divider._write(
                            f"{task_id:>5} | ---[ {color}{status}{reset} ]---\n"
                            f"      | {task_info['cmd']}\n"
                            f"      | {task_info['wd']}\n",
                            console_only=True,
                        )
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when listing tasks: {e}")
        finally:
            logger.divider.word_line("list", console_only=True)
    
    def save(self) -> bool:
        """ **Should be wrapped with lock** """
        try:
            shutil.copy(str(tasker_file), str(tasker_file) + ".copy")
            with open(tasker_file, 'w') as f:
                json.dump(self.tasks, f, indent=4)
            return True
        except Exception as e:
            logger.logger.error(f"Error saving tasks: {e}")
            return False
        except KeyboardInterrupt:
            logger.logger.info(f"Keyboard interrupt received while saving tasks. "
                               "This may cause fatal error. Please check.")
    
    def check_load_tasks(self) -> bool:
        """
        Run before inserting or removing a task.
        Check if tasks are loaded and consistent.
        """
        if self.tasks is None or self.n_tasks is None:
            logger.logger.error("Tasks not loaded. Please load tasks first.")
            return False
        
        if len(self.tasks) != self.n_tasks:
            logger.logger.error("Tasks and n_tasks are not consistent. Please load again.")
            return False

        return True
    
    def check_position(self, pos: int, max_pos: int, min_pos: int=1) -> bool:
        if not isinstance(pos, int) or not isinstance(max_pos, int) or not isinstance(min_pos, int):
            return False
        
        if pos < min_pos or pos > max_pos:
            logger.logger.error(f"Invalid position {pos}.")
            return False
        return True
    
    def insert_task(self, pos: int, task_info: dict) -> bool:
        """
        **Should be wrapped with lock**.
        Insert a task at position POS.
        Task info should be a dictionary with keys 'wd', 'cmd', and 'status'.
        """
        if not self.check_load_tasks(): return False
        if not self.check_position(pos, self.n_tasks + 1):
            return False
        
        try:
            for i in reversed(range(pos+1, self.n_tasks+1 + 1)):
                self.tasks[str(i)] = self.tasks[str(i - 1)]
            self.tasks[str(pos)] = task_info
            self.n_tasks += 1
            return True
        except Exception as e:
            return False
    
    def remove_task(self, pos: int) -> dict:
        """
        **Should be wrapped with lock**.
        Remove the task at position POS and return its task info.
        Return 'False' on error.
        """
        if not self.check_load_tasks(): return False
        if not self.check_position(pos, self.n_tasks):
            return False
        
        try:
            removed_task = self.tasks.pop(str(pos))
            self.n_tasks -= 1
            # Shift tasks down
            for i in range(pos, self.n_tasks + 1):
                self.tasks[str(i)] = self.tasks.pop(str(i + 1))
            return removed_task
        except Exception as e:
            return False
    
    @synchronized()
    def append(self, command: str, work_dir: str=CWD_PATH):
        """ Append a new task to the queue. """
        logger.logger.info(f"[USER OPERATION] Appended task")
        logger.divider.word_line("append")
        try:
            work_dir = str(Path(work_dir).resolve())
            if self._load_tasks():
                if not self.check_valid_tasks():
                    logger.logger.error(f"Task keys are not ordered. Please run `tasker.py {tasker_id} fix` to fix it.")

                elif self.insert_task(self.n_tasks + 1, {
                        "wd": work_dir,
                        "cmd": command,
                        "status": "pending"
                    }):
                    if self.save():
                        logger.divider._write(f"Appended task {self.n_tasks}:\n"
                                              f"    Command: {command}\n"
                                              f"    Work Directory: {work_dir}\n")
                    else: logger.logger.error("Error saving tasks after appending.")
                else: logger.logger.error("Error appending task. Exiting.")
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when appending task: {e}")
        finally:
            logger.divider.word_line("append")
    
    @synchronized()
    def insert(self, pos: int, command: str, work_dir: str=CWD_PATH):
        """ Insert a new task before position POS. """
        logger.logger.info(f"[USER OPERATION] Insert task at position {pos}")
        logger.divider.word_line("insert")
        try:
            work_dir = str(Path(work_dir).resolve())
            if self._load_tasks():
                if pos == -1: pos = self.n_tasks
                if not self.check_valid_tasks():
                    logger.logger.error(f"Task keys are not ordered. Please run `tasker.py {tasker_id} fix` to fix it.")

                elif self.insert_task(pos, {
                        "wd": work_dir,
                        "cmd": command,
                        "status": "pending"
                    }):
                    if self.save():
                        logger.divider._write(f"Inserted task at position {pos}:\n"
                                              f"    Command: {command}\n"
                                              f"    Work Directory: {work_dir}\n")
                    else: logger.logger.error("Error saving tasks after inserting.")
                else: logger.logger.error("Error inserting task. Exiting.")
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when inserting task: {e}")
        finally:
            logger.divider.word_line("insert")

    @synchronized()
    def remove(self, pos: int):
        """ Remove the task at position POS. """
        logger.logger.info(f"[USER OPERATION] Remove task at position {pos}")
        logger.divider.word_line("remove")
        try:
            if self._load_tasks():
                if pos == -1: pos = self.n_tasks
                if not self.check_valid_tasks():
                    logger.logger.error(f"Task keys are not ordered. Please run `tasker.py {tasker_id} fix` to fix it.")
                
                elif not self.check_position(pos, self.n_tasks): pass  # Invalid position
                elif not run_file.exists() or self.tasks[str(pos)]['status'] != "running":
                    confirm = confirm_input(f"Task status at position {pos} is {self.tasks[str(pos)]['status']}. \n"
                                            "Are you sure you want to remove it? (y/n): ").strip().lower()
                    if confirm == 'y':
                        removed_task = self.remove_task(pos)
                        if removed_task:
                            if self.save():
                                logger.divider._write(f"Removed task at position {pos}:\n"
                                                      f"    Command: {removed_task['cmd']}\n"
                                                      f"    Work Directory: {removed_task['wd']}\n"
                                                      f"    Status: {removed_task['status']}\n")
                            else: logger.logger.error("Error saving tasks after removing.")
                        else: logger.logger.error("Error removing task. Exiting.")
                    else:logger.logger.info(f"Canceled removing task at position {pos}.")
                else: logger.logger.error("Cannot removing running task.")
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when removing task: {e}")
        finally:
            logger.divider.word_line("remove")

    @synchronized()
    def move(self, pos: int, target_pos: int):
        """
        Move the task at position POS to TARGET_POS.
        """
        logger.logger.info(f"[USER OPERATION] Move task from position {pos} to {target_pos}")
        logger.divider.word_line("move")
        try:
            if self._load_tasks():
                if pos == -1: pos = self.n_tasks
                if target_pos == -1: target_pos = self.n_tasks
                if not self.check_valid_tasks():
                    logger.logger.error(f"Task keys are not ordered. Please run `tasker.py {tasker_id} fix` to fix it.")
                
                elif pos == target_pos:
                    logger.logger.info(f"Task already at position {pos}.")
                elif not self.check_position(pos, self.n_tasks): pass  # Invalid position
                elif self.insert_task(target_pos + 1 if pos < target_pos else target_pos, self.tasks[str(pos)]) and (
                        self.remove_task(pos if pos < target_pos else pos + 1) ):
                    if self.save():
                        logger.divider._write(f"Moved task from position {pos} to {target_pos}:\n"
                                              f"    Command: {self.tasks[str(target_pos)]['cmd']}\n"
                                              f"    Work Directory: {self.tasks[str(target_pos)]['wd']}\n")
                    else: logger.logger.error("Error saving tasks after moving.")
                else: logger.logger.error("Error moving task. Exiting.")
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when moving task: {e}")
        finally:
            logger.divider.word_line("move")

    @synchronized()
    def rerun(self, pos: int):
        """ Rerun the task at position POS. """
        logger.logger.info(f"[USER OPERATION] Rerun task at position {pos}")
        logger.divider.word_line("rerun")
        try:
            if self._load_tasks():
                if pos == -1: pos = self.n_tasks
                if not self.check_valid_tasks():
                    logger.logger.error(f"Task keys are not ordered. Please run `tasker.py {tasker_id} fix` to fix it.")

                elif self.check_position(pos, self.n_tasks): 
                    self.tasks[str(pos)]["status"] = "pending"
                    if self.save():
                        logger.divider._write(f"Rerun task at position {pos}:\n"
                                              f"    Command: {self.tasks[str(pos)]['cmd']}\n"
                                              f"    Work Directory: {self.tasks[str(pos)]['wd']}\n")
                    else: logger.logger.error("Error saving tasks after rerun.")
                # else: logger.logger.error(f"Invalid position {pos} for rerun.")
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when rerunning task: {e}")
        finally:
            logger.divider.word_line("rerun")

    @synchronized()
    def swap(self, pos1: int, pos2: int):
        logger.logger.info(f"[USER OPERATION] Swap tasks at position {pos1} and {pos2}")
        logger.divider.word_line("swap")
        try:
            if self._load_tasks():
                if pos1 == -1: pos1 = self.n_tasks
                if pos2 == -1: pos2 = self.n_tasks
                if not self.check_valid_tasks():
                    logger.logger.error(f"Task keys are not ordered. Please run `tasker.py {tasker_id} fix` to fix it.")
                
                elif pos1 == pos2 or not self.check_position(pos1, self.n_tasks) or not self.check_position(pos2, self.n_tasks):
                    logger.logger.error(f"Invalid position {pos1} and {pos2} for swap.")
                else:
                    self.tasks[str(pos1)], self.tasks[str(pos2)] = self.tasks[str(pos2)], self.tasks[str(pos1)]
                    if self.save():
                        logger.divider._write(f"Swapped tasks at positions {pos1} and {pos2}, now:\n"
                                              f"{pos1:>5}: {self.tasks[str(pos1)]['cmd']}\n"
                                              f"{pos2:>5}: {self.tasks[str(pos2)]['cmd']}\n")
                    else: logger.logger.error("Error saving tasks after swap.")
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when swapping tasks: {e}")
        finally:
            logger.divider.word_line("swap")
    
    @synchronized()
    def clear(self, status: List[str]=["completed"]):
        """
        Clear tasks with the given status.
        Status can be 'pending', 'completed', or 'failed'.
        """
        logger.logger.info(f"[USER OPERATION] Clear tasks with status: {','.join(status)}")
        logger.divider.word_line("clear")
        try:
            if not all(s in ["pending", "completed", "failed"] for s in status):
                logger.logger.error(f"Invalid status {status}. Must be one of 'pending', 'completed', or 'failed'.")

            elif self._load_tasks():
                if not self.check_valid_tasks():
                    logger.logger.error(f"Task keys are not ordered. Please run `tasker.py {tasker_id} fix` to fix it.")
                
                else:
                    tasks_to_remove = [k for k, v in self.tasks.items() if v['status'] in status]
                    if not tasks_to_remove:
                        logger.logger.info("No tasks with specific status found.")
                    else:
                        print(f"{len(tasks_to_remove)} tasks:")
                        for task_id in tasks_to_remove: print(f"  `{self.tasks[task_id]['cmd']}`")
                        confirm = confirm_input("will be removed. Are you sure you want to remove them? (y/n): ").strip().lower()
                        if confirm == 'y':
                            cleared = []
                            for task_id in reversed(tasks_to_remove):
                                if self.remove_task(int(task_id)):
                                    cleared.append(task_id)
                                else: logger.logger.error(f"Error removing task {task_id}.")
                            if self.save():
                                logger.divider.write(f"Cleared {len(cleared)} tasks: " 
                                                     f"{', '.join(reversed(cleared))}.")
                            else: logger.logger.error("Error saving tasks after clearing.")
                        else: logger.logger.info(f"Canceled clearing tasks with specific status.")
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when clearing tasks: {e}")
        finally:
            logger.divider.word_line("clear")
    
    @synchronized()
    def fix(self):
        """
        Fix the task keys to be ordered.
        This should be run if the task keys are not ordered.
        """
        logger.logger.info("[USER OPERATION] Fix task keys")
        logger.divider.word_line("fix")
        try:
            if self._load_tasks():
                if self.check_valid_tasks():
                    logger.logger.info("Task keys are already ordered.")
                else:
                    task_ids = sorted(self.tasks.keys(), key=int)
                    if len(task_ids) == self.n_tasks:
                        new_tasks = {str(i): self.tasks[task_ids[i - 1]]
                                    for i in range(1, self.n_tasks + 1)}
                        self.tasks = new_tasks
                        if self.save():
                            logger.divider.write(f"Fixed task keys. Now they are ordered: "
                                                 f"{', '.join(self.tasks.keys())}.")
                        else: logger.logger.error("Error saving tasks after fixing.")
                    else: logger.logger.error("Failed to fix task keys. Number of task IDs and tasks not match.")
            else: logger.logger.error("Failed to load tasks. Please check the tasker file.")
        except Exception as e:
            logger.logger.error(f"Unexpected error when fixing task keys: {e}")
        finally:
            logger.divider.word_line("fix")

    # ----- new operations: interrupt, pause-on-fail toggle, monitor ----- #

    def interrupt(self) -> bool:
        """
        Request interruption of the currently running task.
        Drops a marker file that the run loop watches; escalation is automatic.
        """
        logger.logger.info("[USER OPERATION] Interrupt running task")
        if not run_file.exists():
            logger.logger.warning("Tasker is not running. Nothing to interrupt.")
            return False
        try:
            interrupt_file.touch(exist_ok=True)
            logger.logger.info(
                f"Interrupt requested. Escalation: SIGINT → wait {INTERRUPT_STAGE_TIMEOUT}s → "
                f"double SIGINT → wait {INTERRUPT_STAGE_TIMEOUT}s → SIGKILL."
            )
            return True
        except Exception as e:
            logger.logger.error(f"Failed to request interrupt: {e}")
            return False

    def set_pause_on_fail(self, enabled: Optional[bool] = None) -> bool:
        """
        Toggle or set the pause-on-fail mode. Returns the new state.
        Passing None toggles the current state.
        """
        if enabled is None:
            enabled = not pause_on_fail_file.exists()
        try:
            if enabled:
                pause_on_fail_file.touch(exist_ok=True)
            else:
                if pause_on_fail_file.exists():
                    pause_on_fail_file.unlink()
            logger.logger.info(f"[USER OPERATION] pause-on-fail = {enabled}")
            return enabled
        except Exception as e:
            logger.logger.error(f"Failed to set pause-on-fail: {e}")
            return pause_on_fail_file.exists()

    # ----- monitor ----- #

    def _build_monitor_handler(operator):
        """Returns an HTTP request handler class bound to this operator."""
        op = operator

        class MonitorHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                # Silence default access logging
                return

            def _send_json(self, payload, code=200):
                body = json.dumps(payload, default=str).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, html: str):
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_text(self, text: str, code=200):
                body = text.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if path in ("/", "/index.html"):
                    html_path = Path(__file__).parent / "tasker_monitor.html"
                    if html_path.exists():
                        self._send_html(html_path.read_text(encoding="utf-8"))
                    else:
                        self._send_text(
                            "tasker_monitor.html not found next to tasker_all-in-one.py",
                            code=404,
                        )
                elif path == "/api/state":
                    self._send_json(op._monitor_state())
                elif path == "/api/log":
                    qs = urllib.parse.parse_qs(parsed.query)
                    try:
                        tail = int(qs.get("tail", ["200"])[0])
                    except ValueError:
                        tail = 200
                    self._send_text(op._tail_log(tail))
                else:
                    self._send_text("Not found", code=404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    payload = {}
                action = urllib.parse.urlparse(self.path).path

                if action == "/api/pause":
                    op.pause()
                    self._send_json({"ok": True, "paused": pause_file.exists()})
                elif action == "/api/resume":
                    op.resume()
                    self._send_json({"ok": True, "paused": pause_file.exists()})
                elif action == "/api/interrupt":
                    ok = op.interrupt()
                    self._send_json({"ok": ok})
                elif action == "/api/pause_on_fail":
                    enabled = payload.get("enabled")
                    new_state = op.set_pause_on_fail(enabled)
                    self._send_json({"ok": True, "enabled": new_state})
                elif action == "/api/rerun":
                    pos = int(payload.get("pos", 0))
                    if pos > 0:
                        op.rerun(pos)
                        self._send_json({"ok": True})
                    else:
                        self._send_json({"ok": False, "error": "pos required"}, code=400)
                elif action == "/api/remove":
                    pos = int(payload.get("pos", 0))
                    if pos > 0:
                        # bypass interactive confirmation by calling lower-level path
                        op._remove_no_confirm(pos)
                        self._send_json({"ok": True})
                    else:
                        self._send_json({"ok": False, "error": "pos required"}, code=400)
                else:
                    self._send_text("Not found", code=404)

        return MonitorHandler

    @synchronized()
    def _remove_no_confirm(self, pos: int):
        """Monitor-driven remove without TTY confirmation."""
        try:
            if not self._load_tasks():
                return
            if not self.check_valid_tasks():
                logger.logger.error("Task keys are not ordered.")
                return
            if not self.check_position(pos, self.n_tasks):
                return
            if self.tasks[str(pos)]['status'] == 'running':
                logger.logger.error("Cannot remove a running task.")
                return
            removed = self.remove_task(pos)
            if removed and self.save():
                logger.logger.info(f"[MONITOR] Removed task at pos {pos}: {removed.get('cmd')}")
        except Exception as e:
            logger.logger.error(f"Error in monitor remove: {e}")

    def _monitor_state(self) -> dict:
        # Snapshot of current tasker state for the UI
        tasks = {}
        try:
            if tasker_file.exists():
                with open(tasker_file, "r") as f:
                    tasks = json.load(f)
        except Exception:
            pass
        current = None
        try:
            if current_task_file.exists():
                current = json.loads(current_task_file.read_text())
        except Exception:
            pass
        return {
            "tasker_id": tasker_id,
            "running": run_file.exists(),
            "paused": pause_file.exists(),
            "pause_on_fail": pause_on_fail_file.exists(),
            "interrupt_pending": interrupt_file.exists(),
            "current_task": current,
            "tasks": tasks,
            "now": time.time(),
        }

    def _tail_log(self, n: int = 200) -> str:
        path = Path(logger.divider.log_file)
        if not path.exists():
            return ""
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            return "".join(lines[-n:])
        except Exception as e:
            return f"<error reading log: {e}>"

    def _start_monitor(self, port: int):
        try:
            handler_cls = self._build_monitor_handler()
            httpd = socketserver.ThreadingTCPServer(("127.0.0.1", port), handler_cls)
            httpd.daemon_threads = True
            self._monitor_server = httpd
            self._monitor_thread = threading.Thread(
                target=httpd.serve_forever, name=f"tasker-monitor-{port}", daemon=True
            )
            self._monitor_thread.start()
            logger.logger.info(f"Monitor running at http://127.0.0.1:{port}/")
        except OSError as e:
            logger.logger.error(f"Failed to start monitor on port {port}: {e}")
        except Exception as e:
            logger.logger.error(f"Monitor startup error: {e}")

def get_table_content(tasks: dict) -> str:
    td_class = {"completed": "success", "failed": "error", "running": "warning", "pending": "warning"}
    table_content = """
        <div class="table-container">
        <table>
            <thead>
                <tr>
                    <th>ID</th>
                    <th>Status</th>
                    <th>Command</th>
                    <th>Work Directory</th>
                </tr>
            </thead>
            <tbody>
    """

    for task_id, task_info in tasks.items():
        if not all (k in task_info.keys() for k in ["status", "cmd", "wd"]):
            continue
        status = task_info['status']
        cls = td_class.get(status, "warning")
        table_content += f"""
                <tr>
                    <td class="id-cell">{task_id}</td>
                    <td class="status-cell"><span class="{cls}">{status}</span></td>
                    <td class="command-cell"><code>{task_info['cmd']}</code></td>
                    <td class="directory-cell">{task_info['wd']}</td>
                </tr>
        """

    table_content += """
            </tbody>
        </table>
        </div>
    """
    return table_content


def main(args):
    operator = Operator(args.tasker_id)

    monitor_port = None
    if getattr(args, "monitor", None) is not None:
        # --monitor without value is False (sentinel below); with int value uses it
        monitor_port = args.monitor if isinstance(args.monitor, int) and args.monitor else DEFAULT_MONITOR_PORT

    if args.mode == "run":
        operator.run(monitor_port=monitor_port)

    elif args.mode == "pause":
        operator.pause()

    elif args.mode == "resume":
        operator.resume()

    elif args.mode == "interrupt":
        operator.interrupt()

    elif args.mode == "pof":
        # toggle pause-on-fail; optional first positional arg "on"/"off"
        arg = args.extra[0].lower() if args.extra else None
        if arg in ("on", "true", "1", "yes"):
            new_state = operator.set_pause_on_fail(True)
        elif arg in ("off", "false", "0", "no"):
            new_state = operator.set_pause_on_fail(False)
        else:
            new_state = operator.set_pause_on_fail(None)
        print(f"pause-on-fail: {'ON' if new_state else 'OFF'}")

    elif args.mode == "ls":
        operator.list(only_pending=True)

    elif args.mode == "la":
        operator.list(only_pending=False)

    elif args.mode == "add":
        command = input("Command: ").strip()
        work_dir = input(f"Work directory: (default '.') ").strip() or CWD_PATH
        operator.append(command, work_dir)

    elif args.mode == "in":
        position = int(input("Position to insert at: "))
        command = input("Command: ").strip()
        work_dir = input(f"Work directory: (default '.') ").strip() or CWD_PATH
        operator.insert(position, command, work_dir)

    elif args.mode == "rm":
        position = int(input("Position to remove: "))
        operator.remove(position)

    elif args.mode == "mv":
        pos = int(input("Position to move: "))
        target_pos = int(input("Target position: "))
        operator.move(pos, target_pos)

    elif args.mode == "rerun":
        position = int(input("Position to rerun: "))
        operator.rerun(position)

    elif args.mode == "swap":
        pos1 = int(input("Position 1 to swap: "))
        pos2 = int(input("Position 2 to swap: "))
        operator.swap(pos1, pos2)

    elif args.mode == "clr":
        status_str = input("Status to clear: p - pending, \n"
                           "                 c - completed, \n"
                           "                 f - failed. \n"
                           "(default is c): ").strip().lower() or "c"
        status = []
        if "p" in status_str: status.append("pending")
        if "c" in status_str: status.append("completed")
        if "f" in status_str: status.append("failed")
        operator.clear(status)

    elif args.mode == "fix":
        operator.fix()

    elif args.mode == "help":
        print("Available modes:")
        print("  run         - Run all pending tasks (use --monitor [PORT] for the web UI)")
        print("  pause       - Pause the tasker")
        print("  resume      - Resume the tasker")
        print("  interrupt   - Interrupt the currently running task (escalates SIGINT → KILL)")
        print("  pof [on|off] - Toggle (or set) 'pause if task fails' mode")
        print("  ls          - List pending tasks (console only, not logged)")
        print("  la          - List all tasks (console only, not logged)")
        print("  add         - Add a new task")
        print("  in          - Insert a task at a specific position")
        print("  rm          - Remove a task at a specific position")
        print("  mv          - Move a task to a different position")
        print("  rerun       - Rerun a task at a specific position")
        print("  swap        - Swap two tasks at specified positions")
        print("  clr         - Clear tasks with specific status")
        print("  fix         - Fix task keys to be ordered")

    else:
        logger.logger.error(f"Unknown mode: {args.mode}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Simple queue-based task runner.")
    parser.add_argument("tasker_id", type=str, help="Tasker ID to identify the task queue")
    parser.add_argument("mode", type=str, help="Execute mode (try `help`)")
    parser.add_argument("extra", nargs="*", help="Optional positional args for some modes")
    parser.add_argument(
        "--monitor",
        nargs="?",
        type=int,
        const=DEFAULT_MONITOR_PORT,
        default=None,
        help=f"Start the web monitor on the given port (default {DEFAULT_MONITOR_PORT}) when running `run`",
    )
    args = parser.parse_args()
    main(args)