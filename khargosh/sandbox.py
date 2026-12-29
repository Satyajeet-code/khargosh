"""The sandbox: what a command can reach (D50 to D55).

Bubblewrap (`bwrap`) starts a command in an EMPTY view of the computer. The
command sees only the things that a flag adds. So the flags in `wrap()` are the
allow-list: to know what a command can see, read that method.

Bubblewrap does not limit memory or CPU, and it is not a virtual machine. It
also does not protect the project folder: the agent must be able to edit it.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

from khargosh.config import SandboxSettings

# A value from a .env file becomes this text, so the model knows that the value is set (D50).
HIDDEN = "<hidden>"

# A command gets only these environment variables (D54). All others are treated as secrets.
_ALLOWED_VARIABLES = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "TERM",
    "TMPDIR",
    "CONDA_PREFIX",
    "CONDA_DEFAULT_ENV",
)

# We do not look for .env files in these folders. They can be very large, and they do not hold your own files.
_SKIPPED_FOLDERS = {".git", "node_modules"}


class SandboxError(Exception):
    """The sandbox cannot start. Khargosh stops; it never continues without the sandbox (D51)."""


class Sandbox:
    def __init__(self, settings: SandboxSettings, project: Path) -> None:
        self.project = project.resolve()
        self.extra_paths = [Path(path).expanduser().absolute() for path in settings.extra_read_paths]

    def check(self) -> None:
        """Start the sandbox one time with an empty command. Raise SandboxError if it does not work."""
        # Bubblewrap needs Linux namespaces. macOS and Windows do not have them (D56).
        if sys.platform != "linux":
            raise SandboxError(
                "The sandbox works only on Linux. On Windows, use WSL2.\n"
                "To work without the sandbox, set enabled = false under [tools.sandbox] in config.toml."
            )

        # The project is read-write. If it contains the home folder, the sandbox protects nothing.
        if Path.home().resolve().is_relative_to(self.project):
            raise SandboxError(f"{self.project} contains your home folder. Start Khargosh in a project folder.")

        args, files = self.wrap("true")
        try:
            result = subprocess.run(
                args,
                env=clean_environment(),
                pass_fds=files,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )
        except FileNotFoundError:
            raise SandboxError("bubblewrap is not installed. On Ubuntu: sudo apt install bubblewrap") from None
        finally:
            close_files(files)
        if result.returncode != 0:
            raise SandboxError(
                f"bubblewrap could not start: {result.stderr.strip()}\n"
                "To work without the sandbox, set enabled = false under [tools.sandbox] in config.toml."
            )

    def wrap(self, command: str) -> tuple[list[str], list[int]]:
        """Return the bwrap arguments for a command, and the open files that bwrap must receive.

        The arguments are a list, not one string, because a folder name can contain a space.
        The order is important: a later flag covers an earlier one.
        """
        home = str(Path.home())
        project = str(self.project)

        args = ["bwrap"]
        args += ["--unshare-all"]  # no network, and no view of other processes (D53)
        args += ["--die-with-parent"]  # no forgotten commands when Khargosh stops

        # The system programs and settings, read-only.
        args += ["--ro-bind", "/usr", "/usr"]
        args += ["--symlink", "usr/bin", "/bin"]
        args += ["--symlink", "usr/lib", "/lib"]
        args += ["--symlink", "usr/lib64", "/lib64"]
        args += ["--ro-bind", "/etc", "/etc"]
        args += ["--proc", "/proc"]
        args += ["--dev", "/dev"]

        # Empty folders in memory. They disappear when the command ends.
        args += ["--tmpfs", "/tmp"]
        args += ["--tmpfs", home]

        # Read-only parts of the home folder. "try" means: no error if the path does not exist.
        args += ["--ro-bind-try", f"{home}/miniconda3", f"{home}/miniconda3"]
        args += ["--ro-bind-try", f"{home}/.gitconfig", f"{home}/.gitconfig"]
        for path in self.extra_paths:
            args += ["--ro-bind", str(path), str(path)]

        # The project, read-write. Its .git is read-only: this protects the history and the git hooks (D52).
        args += ["--bind", project, project]
        args += ["--ro-bind-try", f"{project}/.git", f"{project}/.git"]

        # Put a names-only copy over each .env file (D50, place 2). The copy is in memory, not on the disk.
        files = []
        for path in self.env_files():
            file = _memory_file(_names_only(path))
            files.append(file)
            args += ["--ro-bind-data", str(file), str(path)]

        args += ["--chdir", project]
        args += ["--", "/bin/bash", "-c", command]
        return args, files

    def env_files(self) -> list[Path]:
        """Each .env* file that a command could see, also in subfolders. Searched again for each command."""
        found = set()
        for folder in [self.project, *self.extra_paths]:
            for current, subfolders, names in os.walk(folder):
                subfolders[:] = [name for name in subfolders if name not in _SKIPPED_FOLDERS]
                paths = [Path(current, name) for name in names if name.startswith(".env")]
                # resolve(): if .env is a link, we must cover the real file.
                found.update(path.resolve() for path in paths if path.is_file())
        return sorted(found)


def clean_environment() -> dict[str, str]:
    """The environment for a command. Give it to `bwrap` itself, not only to the command inside it.

    Otherwise the command can read our API keys from /proc/1/environ, because `bwrap` is process 1.
    """
    return {name: os.environ[name] for name in _ALLOWED_VARIABLES if name in os.environ}


def read_env_file(path: Path) -> dict[str, str | None]:
    """The names and values in a .env file. Empty if the file cannot be read."""
    try:
        return dotenv_values(path)
    except (OSError, UnicodeDecodeError):
        return {}


def close_files(files: list[int]) -> None:
    for file in files:
        os.close(file)


def _names_only(path: Path) -> str:
    """Example: OPEN_AI_KEY=sk-xxxx becomes OPEN_AI_KEY=<hidden>. An empty value stays empty.

    Comments are left out, because a comment can contain an old key. A line with
    no "=" is left out too, because it can be a key that has no name.
    """
    values = read_env_file(path)
    return "".join(f"{name}={HIDDEN if value else ''}\n" for name, value in values.items() if value is not None)


def _memory_file(text: str) -> int:
    """Make a file that exists only in memory, and return its number (file descriptor)."""
    file = os.memfd_create("khargosh-env")
    os.write(file, text.encode())
    os.lseek(file, 0, os.SEEK_SET)  # back to the start, so bwrap reads from the beginning
    return file
