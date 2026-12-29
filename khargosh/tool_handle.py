"""Run the tool calls that the model makes (D27, D30, D37, D45, D46).

`ToolRunner` holds the three things that every tool needs: the tool settings,
`show` (print a progress line), and `approve` (ask the user y/n). They are
stored one time, so the methods do not pass them along.

The order for each tool call:
    execute()       find the handler by the tool's name, convert the JSON arguments to a dictionary
    handle_bash()   check the arguments, ask the user y/n, run the command
    run_bash()      run the command in the sandbox with a time limit; stop it and its child processes if needed

No method here raises for a bad tool call. The model must get a result for
EVERY tool call, so a problem becomes an "ERROR: ..." result that the model can
read and fix. (The OpenAI message format has no error flag, D37.)

Safety:
- A command runs in the sandbox (sandbox.py). The model can ask to run it outside; then you see a warning (D55).
- You approve each command before it runs, inside and outside the sandbox.
- A command does not get the API keys as environment variables, inside and outside the sandbox (D54).
- A command cannot read from the keyboard (stdin is empty), so it cannot hang on a question.
- A command that runs too long is stopped.
- The model never sees a value from a .env file. The output shows NAME=<hidden> (D50).
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from pathlib import Path
from typing import Any

from khargosh import observability
from khargosh.config import REPO_ROOT, ToolSettings
from khargosh.sandbox import HIDDEN, Sandbox, clean_environment, close_files, read_env_file
from khargosh.schemas import ApproveFn, ShowFn
from khargosh.tools import TOOLS

# Shorter values are not hidden. A value like "1" or "true" would replace every "1" or "true" in the output.
_MIN_SECRET_LENGTH = 8


class ToolRunner:
    def __init__(self, settings: ToolSettings, show: ShowFn, approve: ApproveFn) -> None:
        self.settings = settings
        self.show = show
        self.approve = approve
        self._secrets: set[str] = set()  # every .env value seen in this session (D50)
        # Tool name -> the method that handles it. The names must match the definitions in tools.py.
        self._handlers = {
            "bash": self.handle_bash,
        }
        self._check_handlers()  # stops at start-up if tools.py and this file do not match
        self.sandbox = Sandbox(settings.sandbox, project=Path.cwd())
        if settings.sandbox.enabled:
            self.sandbox.check()  # stops at start-up if bubblewrap does not work (D51)

    async def execute(self, call: Any) -> str:
        """Run one tool call and return the text for the model."""
        name = call.function.name  # a plain string, for example "bash"
        handler = self._handlers.get(name)
        if handler is None:
            return f"ERROR: unknown tool {name!r}. Available tools: {', '.join(self._handlers)}."

        # call.function.arguments is a STRING that contains JSON, for example '{"command": "ls -la"}'.
        try:
            arguments = json.loads(call.function.arguments or "{}")
        except json.JSONDecodeError as error:
            return f"ERROR: the tool arguments are not valid JSON ({error})."
        if not isinstance(arguments, dict):
            return "ERROR: the tool arguments must be a JSON object."

        return await handler(arguments)

    async def handle_bash(self, arguments: dict[str, Any]) -> str:
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return "ERROR: 'command' must be a non-empty string."

        in_sandbox = arguments.get("sandbox", True)
        if not isinstance(in_sandbox, bool):
            return "ERROR: 'sandbox' must be true or false."
        in_sandbox = in_sandbox and self.settings.sandbox.enabled

        warning = "" if in_sandbox else "⚠ OUTSIDE THE SANDBOX: "  # D55
        if not self.approve(f"{warning}$ {command}"):  # D30
            self.show("[declined]")
            return "The user declined this action. Do not try it again. Ask the user how to continue."

        output = await self.run_bash(command, in_sandbox)
        self.show(_preview(output))
        return output

    @observability.observe(name="bash", as_type="tool")
    async def run_bash(self, command: str, in_sandbox: bool = True) -> str:
        timeout_seconds = self.settings.bash.timeout_seconds
        self._remember_secrets()
        if in_sandbox:
            args, files = self.sandbox.wrap(command)
        else:
            args, files = ["/bin/bash", "-c", command], []

        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=clean_environment(),  # no API keys (D54)
                pass_fds=files,  # the names-only .env copies
                # A new process group, so we can stop the command AND every child process it starts.
                start_new_session=True,
            )
        except (OSError, ValueError) as error:  # for example: bwrap was removed, or the command has a null character
            return f"ERROR: the command could not start ({error})."
        finally:
            close_files(files)  # the new process has its own copies

        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
        except TimeoutError:
            _kill(process)
            await process.wait()
            return f"ERROR: the command did not finish in {timeout_seconds} seconds and was stopped."
        except asyncio.CancelledError:  # Ctrl+C while the command runs
            _kill(process)
            raise

        # Hide the secrets BEFORE truncation. Truncation can cut a value in two, and then the mask does not find it.
        text = self._hide_secrets(stdout.decode("utf-8", errors="replace"))
        return f"exit code: {process.returncode}\n{_truncate(text, self.settings.bash.max_output_chars)}"

    def _remember_secrets(self) -> None:
        """Read the .env values BEFORE a command runs, because the command can rename or delete a .env file."""
        for path in [REPO_ROOT / ".env", *self.sandbox.env_files()]:
            values = read_env_file(path).values()
            self._secrets.update(value for value in values if value and len(value) >= _MIN_SECRET_LENGTH)

    def _hide_secrets(self, text: str) -> str:
        """Replace each .env value in the text with <hidden> (D50, place 1).

        In the sandbox, the .env files are already names-only copies. This mask is
        mainly for a command that runs OUTSIDE the sandbox.
        """
        # Longest first. If one value contains another value, the longer one is hidden in one piece.
        for value in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(value, HIDDEN)
        return text

    def _check_handlers(self) -> None:
        """Stop if a definition has no handler, or a handler has no definition."""
        defined = {tool["function"]["name"] for tool in TOOLS}
        missing = defined - self._handlers.keys()
        extra = self._handlers.keys() - defined
        if missing or extra:
            raise RuntimeError(f"tools.py and tool_handle.py do not match. No handler: {missing}. No definition: {extra}.")


def _kill(process: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)  # Linux and macOS
    except ProcessLookupError:
        pass  # the process already stopped


def _truncate(text: str, limit: int) -> str:
    """Keep the start and the end. Errors are often at the end of the output."""
    if len(text) <= limit:
        return text
    half = limit // 2
    omitted = len(text) - 2 * half
    return f"{text[:half]}\n\n... [{omitted} characters omitted] ...\n\n{text[-half:]}"


def _preview(output: str, lines: int = 8) -> str:
    """A short view of the output for the terminal. The model gets the full output."""
    all_lines = output.splitlines()
    shown = "\n".join(all_lines[:lines])
    if len(all_lines) > lines:
        shown += f"\n... ({len(all_lines) - lines} more lines)"
    return shown
