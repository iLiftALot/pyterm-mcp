from __future__ import annotations

import asyncio
import json
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Iterator, cast

import mcp.types
import pytest
from fastmcp import Client, Context
from fastmcp.client.client import CallToolResult
from fastmcp.tools import ToolResult
from iterm2_api_wrapper.core.typings import CommandExecutionResult, CommandExecutionStatus, CommandExitCode
from pydantic import ValidationError
from typing_extensions import Self

from pyterm_mcp import auto_cli, cli
from pyterm_mcp import main as pyterm_main
from pyterm_mcp.types import CommandOperation, CommandResult

if TYPE_CHECKING:
    from typing_extensions import Self


_UNSET = object()


class DummyState:
    def __init__(
        self,
        *,
        result: CommandExecutionResult | None = None,
        exc: Exception | None = None,
        escape_exc: Exception | None = None,
    ) -> None:
        self.result = result or execution_result(" command output \n")
        self.exc = exc
        self.escape_exc = escape_exc
        self.calls: list[dict[str, Any]] = []
        self.escape_calls: list[tuple[tuple[str, ...], bool]] = []

    async def run_command(
        self, command: str, *, path: str | None, suppress_broadcast: bool, timeout: float
    ) -> CommandExecutionResult:
        self.calls.append({
            "command": command,
            "path": path,
            "suppress_broadcast": suppress_broadcast,
            "timeout": timeout,
        })
        if self.exc is not None:
            raise self.exc
        return self.result

    async def send_escape_sequence(self, *sequences: str, broadcast: bool) -> None:
        self.escape_calls.append((sequences, broadcast))
        if self.escape_exc is not None:
            raise self.escape_exc


class DummyClient:
    def __init__(self, state: DummyState) -> None:
        self.state = state

    async def get_state_async(self) -> DummyState:
        return self.state


@dataclass(frozen=True)
class DummyContext:
    @property
    def session_id(self) -> str:
        return "test-session"

    @classmethod
    def asContext(cls) -> Context:
        return cast(Context, cls())


def fake_context() -> Context:
    return DummyContext.asContext()


def fake_call_tool_result(
    content: list[mcp.types.ContentBlock] | None = None,
    structured_content: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
    data: Any = None,
    is_error: bool = False,
) -> CallToolResult:
    return CallToolResult(
        content=content if content is not None else [],
        structured_content=structured_content,
        meta=meta,
        data=data,
        is_error=is_error,
    )


def command_status(
    *,
    command: str | None = "echo hi",
    exit_code: CommandExitCode | int = CommandExitCode.SUCCESS,
    timed_out: bool = False,
) -> CommandExecutionStatus:
    return CommandExecutionStatus(prompt_id="prompt-1", command=command, exit_code=exit_code, timed_out=timed_out)


def execution_result(
    output: str = "command output", status: CommandExecutionStatus | object | None = _UNSET
) -> CommandExecutionResult:
    resolved_status = command_status() if status is _UNSET else status
    assert resolved_status is None or isinstance(resolved_status, CommandExecutionStatus)
    return CommandExecutionResult(output=output, status=resolved_status)


async def cancel_pending_operations() -> None:
    pending = [
        op.task
        for session in pyterm_main._RUNNING_COMMANDS.values()
        for op in session.operations.values()
        if not op.task.done()
    ]
    for task in pending:
        task.cancel()
    for task in pending:
        with suppress(asyncio.CancelledError):
            await task
    pyterm_main._RUNNING_COMMANDS.clear()
    pyterm_main._COMPLETED_COMMANDS.clear()


def assert_state(result: ToolResult, is_error: bool = False) -> dict[str, Any]:
    assert result.is_error is is_error
    assert result.content is not None
    result_state = cast(dict[str, Any], result.meta)
    return result_state


@pytest.fixture()
def clear_running_commands() -> Iterator[None]:
    pyterm_main._RUNNING_COMMANDS.clear()
    pyterm_main._COMPLETED_COMMANDS.clear()
    yield
    pyterm_main._RUNNING_COMMANDS.clear()
    pyterm_main._COMPLETED_COMMANDS.clear()


@pytest.mark.parametrize(
    "status", ["running", "success", "failed", "unknown_error", "timeout", "cancelled", "not_found"]
)
def test_command_result_accepts_current_status_values(status: pyterm_main.CommandStatus) -> None:
    result = CommandResult(
        status=status, command="pwd", exit_code=0, suppress_broadcast=False, path=None, timeout=1.0, output="ok"
    )

    assert result.model_dump() == {
        "status": status,
        "command": "pwd",
        "exit_code": 0,
        "suppress_broadcast": False,
        "path": None,
        "timeout": 1.0,
        "output": "ok",
    }


def test_command_result_rejects_unknown_status() -> None:
    with pytest.raises(ValidationError):
        CommandResult(
            status="pending",  # type: ignore[arg-type]
            command="pwd",
            exit_code=1,
            suppress_broadcast=False,
            path=None,
            timeout=1.0,
            output="ok",
        )


def test_fastmcp_server_exposes_current_source_tool_surface() -> None:
    async def scenario() -> set[str]:
        async with Client(pyterm_main.mcp) as client:
            return {tool.name for tool in await client.list_tools()}

    assert asyncio.run(scenario()) == {"get_screenshot", "send_command", "get_selection", "sendEscapeSequence"}


def test_get_state_uses_session_scoped_shared_client(monkeypatch: pytest.MonkeyPatch) -> None:
    state = DummyState()
    calls: list[dict[str, Any]] = []

    async def fake_get_shared_client(**kwargs: Any) -> DummyClient:
        calls.append(kwargs)
        return DummyClient(state)

    monkeypatch.setattr(pyterm_main, "get_shared_client", fake_get_shared_client)
    monkeypatch.setattr(pyterm_main, "_ENV", {"IT2_DEFAULT_PROFILE": "custom-profile", "IT2_DEBUG": "yes"})

    result = asyncio.run(pyterm_main._get_state_for_session(fake_context().session_id))

    assert result is state
    assert calls == [
        {
            "service_name": "pyterm-mcp",
            "extra_id": "test-session",
            "dedicated_profile_name": "custom-profile",
            "debug": True,
        }
    ]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (None, "not_found"),
        (command_status(exit_code=CommandExitCode.SUCCESS), "success"),
        (command_status(exit_code=CommandExitCode.GENERAL_FAILURE), "failed"),
        (command_status(exit_code=CommandExitCode.GENERAL_FAILURE, timed_out=True), "timeout"),
    ],
)
def test_configure_status_maps_wrapper_execution_status(
    status: CommandExecutionStatus | None, expected: pyterm_main.CommandStatus
) -> None:
    assert pyterm_main._configure_status(status) == expected


@pytest.mark.parametrize(
    ("broadcast", "expected_suppress_broadcast"),
    [(True, False), (False, True)],
    ids=["allow-broadcast", "suppress-broadcast"],
)
def test_send_command_helper_uses_wrapper_output_and_reported_command(
    monkeypatch: pytest.MonkeyPatch, broadcast: bool, expected_suppress_broadcast: bool
) -> None:
    state = DummyState(result=execution_result(" hello from terminal \n", command_status(command="echo actual")))

    async def fake_get_shared_client(**kwargs: Any) -> DummyClient:
        return DummyClient(state)

    monkeypatch.setattr(pyterm_main, "get_shared_client", fake_get_shared_client)

    result = asyncio.run(
        pyterm_main._send_command("echo hi", path="/tmp", suppress_broadcast=broadcast, timeout=2.5, ctx=fake_context())
    )

    assert result == CommandResult(
        status="success",
        command="echo actual",
        exit_code=0,
        suppress_broadcast=broadcast,
        path="/tmp",
        timeout=2.5,
        output=" hello from terminal \n",
    )
    assert state.calls == [
        {"command": "echo hi", "suppress_broadcast": expected_suppress_broadcast, "path": "/tmp", "timeout": 2.5}
    ]


def test_send_command_helper_falls_back_to_requested_command_when_status_has_no_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = DummyState(result=execution_result("ok", command_status(command=None)))

    async def fake_get_shared_client(**kwargs: Any) -> DummyClient:
        return DummyClient(state)

    monkeypatch.setattr(pyterm_main, "get_shared_client", fake_get_shared_client)

    result = asyncio.run(pyterm_main._send_command("echo requested", ctx=fake_context()))

    assert result.status == "success"
    assert result.command == "echo requested"
    assert state.calls[0]["suppress_broadcast"] is True


def test_send_command_helper_reports_unknown_when_shell_integration_status_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = DummyState(result=CommandExecutionResult(output="", status=None))

    async def fake_get_shared_client(**kwargs: Any) -> DummyClient:
        return DummyClient(state)

    monkeypatch.setattr(pyterm_main, "get_shared_client", fake_get_shared_client)

    result = asyncio.run(pyterm_main._send_command("true", ctx=fake_context()))

    assert result.status == "not_found"
    assert result.output == ""


def test_send_command_helper_returns_error_result(monkeypatch: pytest.MonkeyPatch) -> None:
    state = DummyState(exc=RuntimeError("terminal unavailable"))

    async def fake_get_shared_client(**kwargs: Any) -> DummyClient:
        return DummyClient(state)

    monkeypatch.setattr(pyterm_main, "get_shared_client", fake_get_shared_client)

    result = asyncio.run(pyterm_main._send_command("pwd", timeout=0.5, ctx=fake_context()))

    assert result == CommandResult(
        status="unknown_error",
        command="pwd",
        exit_code=1,
        suppress_broadcast=False,
        path=None,
        timeout=0.5,
        output="terminal unavailable",
    )


def test_interrupt_terminal_sends_ctrl_c_and_swallows_delivery_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    working_state = DummyState()

    async def get_working_state_for_session(session_id: str) -> DummyState:
        assert session_id == "test-session"
        return working_state

    monkeypatch.setattr(pyterm_main, "_get_state_for_session", get_working_state_for_session)
    asyncio.run(pyterm_main._interrupt_terminal(broadcast=True, ctx=fake_context()))
    assert working_state.escape_calls == [(("CNTRL_C", "CNTRL_C"), True)]
    failing_state = DummyState(escape_exc=RuntimeError("rpc unavailable"))

    async def get_failing_state_for_session(session_id: str) -> DummyState:
        assert session_id == "test-session"
        return failing_state

    monkeypatch.setattr(pyterm_main, "_get_state_for_session", get_failing_state_for_session)
    asyncio.run(pyterm_main._interrupt_terminal(broadcast=False, ctx=fake_context()))


def test_send_command_tool_returns_text_content_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_send_command(
        command: str, *, path: str | None, suppress_broadcast: bool, timeout: float, ctx: Any
    ) -> CommandResult:
        return CommandResult(
            status="success",
            command=command,
            exit_code=0,
            suppress_broadcast=suppress_broadcast,
            path=path,
            timeout=timeout,
            output="done",
        )

    monkeypatch.setattr(pyterm_main, "_send_command", fake_send_command)

    result = asyncio.run(
        pyterm_main.send_command(fake_context(), "date", path=None, suppress_broadcast=False, timeout=3.0)
    )
    state = assert_state(result)

    assert len(result.content) == 1
    assert result.content[0].type == "text"
    assert result.content[0].text == "done"

    assert state["status"] == "success"
    assert state["command"] == "date"
    assert state["suppress_broadcast"] is False
    assert state["path"] is None
    assert state["timeout"] == pytest.approx(3.0)
    assert state["output"] == "done"
    assert state["is_done"] is True
    assert isinstance(state["command_id"], str)
    assert state["command_id"]
    assert pyterm_main._RUNNING_COMMANDS == {}
    assert state["command_id"] in pyterm_main._COMPLETED_COMMANDS["test-session"].operations


def test_send_command_tool_returns_structured_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_send_command(
        command: str, *, path: str | None, suppress_broadcast: bool, timeout: float, ctx: Any
    ) -> CommandResult:
        return CommandResult(
            status="unknown_error",
            command=command,
            exit_code=1,
            suppress_broadcast=suppress_broadcast,
            path=path,
            timeout=timeout,
            output="boom",
        )

    monkeypatch.setattr(pyterm_main, "_send_command", fake_send_command)

    result = asyncio.run(
        pyterm_main.send_command(fake_context(), "date", path="/work", suppress_broadcast=True, timeout=3.0)
    )
    state = assert_state(result, False)

    assert len(result.content) == 1
    assert result.content[0].type == "text"
    assert result.content[0].text == "boom"

    assert state["status"] == "unknown_error"
    assert state["command"] == "date"
    assert state["suppress_broadcast"] is True
    assert state["path"] == "/work"
    assert state["timeout"] == pytest.approx(3.0)
    assert state["output"] == "boom"
    assert state["is_done"] is True
    assert isinstance(state["command_id"], str)
    assert state["command_id"]
    assert pyterm_main._RUNNING_COMMANDS == {}
    assert state["command_id"] in pyterm_main._COMPLETED_COMMANDS["test-session"].operations


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_output"),
    [
        (asyncio.CancelledError(), "cancelled", "Command was cancelled."),
        (TimeoutError("too slow"), "timeout", "too slow"),
        (RuntimeError("boom"), "unknown_error", "boom"),
    ],
)
def test_operation_state_maps_terminal_task_failures(
    exc: BaseException, expected_status: pyterm_main.CommandStatus, expected_output: str
) -> None:
    async def scenario() -> None:
        async def fail() -> CommandResult:
            raise exc

        command_id = "op-1:test-session"
        task = asyncio.create_task(fail())
        with suppress(BaseException):
            await task
        pyterm_main._store_operation(
            pyterm_main._RUNNING_COMMANDS,
            CommandOperation(
                command_id=command_id,
                session_id="test-session",
                command="cmd",
                path=None,
                suppress_broadcast=False,
                timeout=1.0,
                task=task,
            ),
        )

        state = pyterm_main._operation_state(command_id)

        assert state.status == expected_status
        assert state.output == expected_output
        assert state.is_done is True

    asyncio.run(scenario())


def test_cli_inspect_runs_fastmcp_dev_with_project_relative_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def fake_run_cmd(arg_string: str, **kwargs: Any) -> None:
        calls.append({"arg_string": arg_string, **kwargs})

    monkeypatch.setattr(cli, "_run_cmd", fake_run_cmd)
    monkeypatch.chdir(Path(__file__).resolve().parents[1])

    cli.inspect()

    assert calls == [
        {
            "arg_string": "lsof -ti :6274 | xargs kill -9",
            "shell": True,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        },
        {
            "arg_string": "lsof -ti :6277 | xargs kill -9",
            "shell": True,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        },
        {"arg_string": "fastmcp dev inspector src/pyterm_mcp/main.py"},
    ]


def test_cli_generate_cli_builds_fastmcp_generate_cli_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(cli, "_run_cmd", calls.append)

    cli.generate_cli(spec="src/pyterm_mcp/main.py", output="src/pyterm_mcp/auto_cli.py", force=False)
    cli.generate_cli(spec="server.py", output="generated.py", force=True)

    assert calls == [
        "fastmcp generate-cli --server-spec src/pyterm_mcp/main.py --output src/pyterm_mcp/auto_cli.py",
        "fastmcp generate-cli -f --server-spec server.py --output generated.py",
    ]


def test_run_cmd_prints_subprocess_error(monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[str] = []

    def fake_run(command: list[str] | str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(2, command, output="stdout text", stderr="stderr text")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.console, "print", lambda value: printed.append(str(value)))
    monkeypatch.chdir(Path(__file__).resolve().parents[1])

    cli._run_cmd("mcp dev src/pyterm_mcp/main.py")

    assert printed == [
        "[red]Error:[/red] Command '['mcp', 'dev', 'src/pyterm_mcp/main.py']' returned non-zero exit status 2."
    ]


def test_run_cmd_prints_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[str] = []

    def fake_run(command: list[str] | str, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.console, "print", lambda value: printed.append(str(value)))

    cli._run_cmd("fastmcp dev inspector src/pyterm_mcp/main.py")

    assert printed == ["\n[yellow]MCP inspector stopped.[/yellow]"]


def test_generated_cli_prints_structured_tool_results(monkeypatch: pytest.MonkeyPatch) -> None:
    printed_json: list[str] = []
    monkeypatch.setattr(auto_cli.console, "print_json", printed_json.append)

    auto_cli._print_tool_result(fake_call_tool_result(is_error=False, structured_content={"status": "success"}))

    assert json.loads(printed_json[0]) == {"status": "success"}


def test_generated_cli_prints_error_and_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[str] = []
    monkeypatch.setattr(auto_cli.console, "print", printed.append)

    with pytest.raises(SystemExit) as exc:
        auto_cli._print_tool_result(
            fake_call_tool_result(
                is_error=True, structured_content=None, content=[mcp.types.TextContent(type="text", text="boom")]
            )
        )

    assert exc.value.code == 1
    assert printed == ["[bold red]Error:[/bold red] boom"]


def test_generated_cli_call_tool_filters_empty_optional_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    printed: list[Any] = []

    class FakeClient:
        def __init__(self, spec: object) -> None:
            self.spec = spec

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def call_tool(self, tool_name: str, arguments: dict[str, Any], *, raise_on_error: bool) -> Any:
            calls.append({
                "tool_name": tool_name,
                "arguments": arguments,
                "raise_on_error": raise_on_error,
                "spec": self.spec,
            })
            return SimpleNamespace(is_error=False, structured_content=None, content=[])

    monkeypatch.setattr(auto_cli, "Client", FakeClient)
    monkeypatch.setattr(auto_cli, "_print_tool_result", printed.append)

    asyncio.run(auto_cli._call_tool("send_command", {"keep": 1, "none": None, "empty": [], "items": ["value"]}))

    assert calls == [
        {
            "tool_name": "send_command",
            "arguments": {"keep": 1, "items": ["value"]},
            "raise_on_error": False,
            "spec": auto_cli.CLIENT_SPEC,
        }
    ]
    assert len(printed) == 1


def test_generated_cli_tool_wrappers_parse_json_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call_tool(tool_name: str, arguments: dict[str, Any]) -> None:
        calls.append((tool_name, arguments))

    monkeypatch.setattr(auto_cli, "_call_tool", fake_call_tool)

    asyncio.run(auto_cli.send_command(command="pwd", path='"/tmp/project"', broadcast=True, timeout=2.5))
    asyncio.run(auto_cli.get_selection())

    assert calls == [
        ("send_command", {"command": "pwd", "path": "/tmp/project", "broadcast": True, "timeout": 2.5}),
        ("get_selection", {}),
    ]
