from __future__ import annotations

import asyncio
import os
import sys

# from contextlib import suppress
from typing import overload
from uuid import uuid4

import fastmcp
import iterm2
from fastmcp import Context, FastMCP
from fastmcp.tools import ToolResult

# from iterm2.lifecycle import EachSessionOnceMonitor
from iterm2_api_wrapper import CommandExecutionResult, CommandExecutionStatus, get_shared_client, iTermState
from iterm2_api_wrapper.core.typings import HexCodeKey
from mcp_types import ImageContent

from pyterm_mcp.logger import get_logger
from pyterm_mcp.types import (
    CommandOperation,
    CommandResult,
    CommandSession,
    CommandState,
    CommandStatus,
    SupportsSessionId,
)


mcp_settings = fastmcp.Settings(
    client_log_level="debug",
    transport="stdio",
    enable_rich_logging=True,
    enable_rich_tracebacks=True,
    check_for_updates="stable",
    log_enabled=True,
    log_level="DEBUG",
    port=8081,
    debug=True,
)

for name, value in mcp_settings.model_dump(exclude_unset=True).items():
    fastmcp.settings.set_setting(name, value)

mcp = FastMCP(
    name="pyterm-mcp",
    instructions="A tool to interact with the user's terminal. Use this tool to run commands in the user's environment and get the output.",
    client_log_level="debug",
)
logger = get_logger()

_RUNNING_COMMANDS: dict[str, CommandSession] = {}
_COMPLETED_COMMANDS: dict[str, CommandSession] = {}
_ENV = os.environ


@logger.contextualize(context="Obtaining shared client for session ID")
async def _get_state_for_session(session_id: str) -> iTermState:
    profile_name: str | None = _ENV.get("IT2_DEFAULT_PROFILE", None)
    debug: bool = _ENV.get("IT2_DEBUG", "0").lower() in {"1", "true", "yes"}

    logger.debug({"profile": profile_name, "debug": debug, "session_id": session_id})

    client = await get_shared_client(
        service_name="pyterm-mcp", extra_id=session_id, dedicated_profile_name=profile_name, debug=debug
    )
    state = await client.get_state_async()
    return state


def _parse_session_id(command_id: str) -> str | None:
    if ":" not in command_id:
        return None
    return command_id.split(":", 1)[1]


def _build_command_id(command_id: str, session_id: str) -> str:
    return f"{command_id}:{session_id}"


def _command_session(store: dict[str, CommandSession], session_id: str) -> CommandSession:
    return store.setdefault(session_id, CommandSession(session_id=session_id))


def _store_operation(store: dict[str, CommandSession], op: CommandOperation) -> None:
    _command_session(store, op.session_id).operations[op.command_id] = op


def _get_operation(store: dict[str, CommandSession], command_id: str) -> CommandOperation | None:
    session_id = _parse_session_id(command_id)
    if session_id is None:
        logger.warning("Failed to parse session ID from command ID: {}", command_id)
        return None

    session = store.get(session_id)
    if session is None:
        logger.warning("No session found for session ID: {}", session_id)
        return None

    logger.debug("Retrieved operation for command ID: {}", command_id)
    return session.operations.get(command_id)


def _pop_operation(store: dict[str, CommandSession], command_id: str) -> CommandOperation | None:
    session_id = _parse_session_id(command_id)
    if session_id is None:
        return None

    session = store.get(session_id)
    if session is None:
        return None

    op = session.operations.pop(command_id, None)
    if not session.operations:
        store.pop(session_id, None)
    return op


def _iter_command_ids(store: dict[str, CommandSession]) -> list[str]:
    return [command_id for session in store.values() for command_id in session.operations]


def _archive_completed_operation(command_id: str) -> CommandOperation | None:
    op = _get_operation(_RUNNING_COMMANDS, command_id)
    if op is None or not op.task.done():
        logger.debug("Operation for command ID: {} is not completed yet", command_id)
        return None

    op = _pop_operation(_RUNNING_COMMANDS, command_id)
    if op is None:
        logger.debug("Failed to pop operation for command ID: {}", command_id)
        return None

    logger.debug("Archiving completed operation for command ID: {}", command_id)
    _store_operation(_COMPLETED_COMMANDS, op)
    return op


def _configure_status(status: CommandExecutionStatus | None) -> CommandStatus:
    if status is None:
        return "not_found"
    if status.timed_out:
        return "timeout"
    if status.was_signaled and status.code in {130, 137, 143}:
        return "cancelled"

    return "success" if status.succeeded is True else "failed"


def _command_tool_result(state: CommandState) -> ToolResult:
    """Convert a command state into the explicit FastMCP tool response."""
    return ToolResult(content=state.output, meta=state.model_dump(mode="json"))


def _default_tool_result(command_id: str) -> ToolResult:
    """Return the current state for an operation as a FastMCP tool result."""
    state = _operation_state(command_id)
    result = _command_tool_result(state)
    return result


@overload
async def _interrupt_terminal(*, broadcast: bool, ctx: SupportsSessionId) -> None: ...
@overload
async def _interrupt_terminal(*, broadcast: bool, session_id: str) -> None: ...
@overload
async def _interrupt_terminal(*, broadcast: bool, ctx: SupportsSessionId, session_id: str) -> None: ...
async def _interrupt_terminal(
    *, broadcast: bool, ctx: SupportsSessionId | None = None, session_id: str | None = None
) -> None:
    """Send Ctrl-C to the active terminal. Best-effort: never fail control tools."""
    try:
        if ctx is None and session_id is None:
            raise ValueError("Either ctx or session_id must be provided.")

        resolved_session_id = session_id if ctx is None else ctx.session_id
        assert resolved_session_id
        state = await _get_state_for_session(resolved_session_id)
        await state.send_escape_sequence("CNTRL_C", "CNTRL_C", broadcast=broadcast)
    except Exception as e:
        if isinstance(e, iterm2.RPCException):
            # TODO: Maybe do something here if using `state.session.async_restart()`...?
            # `state.session.async_restart()` throws `RPCException` if something goes wrong.
            pass
        # Cancellation should not fail just because interrupt delivery failed.


def _operation_state(command_id: str) -> CommandState:
    # Check _COMPLETED_COMMANDS in case the task done_callback already moved it
    op = _get_operation(_RUNNING_COMMANDS, command_id) or _get_operation(_COMPLETED_COMMANDS, command_id)
    if op is None:
        return CommandState(
            command=None,
            suppress_broadcast=False,
            path=None,
            exit_code=None,
            timeout=None,
            command_id=command_id,
            session_id=_parse_session_id(command_id) or "null",
            status="not_found",
            output=f"No command operation found for id: '{command_id}'.",
            is_done=True,
        )

    if not op.task.done():
        return CommandState(
            command_id=op.command_id,
            session_id=op.session_id,
            status="running",
            command=op.command,
            exit_code=None,
            suppress_broadcast=op.suppress_broadcast,
            path=op.path,
            timeout=op.timeout,
            output="Command is still running.",
            is_done=False,
        )

    try:
        result = op.task.result()
    except asyncio.InvalidStateError:
        # future's result isn't yet available
        return CommandState(
            command_id=command_id,
            session_id=_parse_session_id(command_id) or op.session_id,
            status="running",
            command=op.command,
            exit_code=None,
            suppress_broadcast=op.suppress_broadcast,
            path=op.path,
            timeout=op.timeout,
            output="Result not yet available.",
            is_done=False,
        )
    except asyncio.CancelledError:
        return CommandState(
            command_id=op.command_id,
            session_id=op.session_id,
            status="cancelled",
            command=op.command,
            exit_code=None,
            suppress_broadcast=op.suppress_broadcast,
            path=op.path,
            timeout=op.timeout,
            output="Command was cancelled.",
            is_done=True,
        )
    except TimeoutError as exc:
        return CommandState(
            command_id=op.command_id,
            session_id=op.session_id,
            status="timeout",
            command=op.command,
            exit_code=None,
            suppress_broadcast=op.suppress_broadcast,
            path=op.path,
            timeout=op.timeout,
            output=str(exc),
            is_done=True,
        )
    except Exception as exc:
        return CommandState(
            command_id=op.command_id,
            session_id=op.session_id,
            status="unknown_error",
            command=op.command,
            exit_code=None,
            suppress_broadcast=op.suppress_broadcast,
            path=op.path,
            timeout=op.timeout,
            output=str(exc),
            is_done=True,
        )

    return CommandState(
        command_id=op.command_id,
        session_id=op.session_id,
        status=result.status,
        command=result.command,
        exit_code=result.exit_code,
        suppress_broadcast=result.suppress_broadcast,
        path=result.path,
        timeout=result.timeout,
        output=result.output,
        is_done=True,
    )


def _operation_state_and_archive_if_done(command_id: str) -> CommandState:
    state = _operation_state(command_id)
    if state.is_done:
        _archive_completed_operation(command_id)
    return state


def _start_command_operation(
    command: str, *, path: str | None, suppress_broadcast: bool, timeout: float, ctx: SupportsSessionId
) -> CommandState:
    session_id = ctx.session_id
    command_id = _build_command_id(uuid4().hex, session_id)
    task = asyncio.create_task(
        _send_command(command, path=path, suppress_broadcast=suppress_broadcast, timeout=timeout, ctx=ctx),
        name=f"pyterm-mcp:{command_id}",
    )
    task.add_done_callback(lambda _: _archive_completed_operation(command_id))
    op = CommandOperation(
        command_id=command_id,
        session_id=session_id,
        command=command,
        path=path,
        suppress_broadcast=suppress_broadcast,
        timeout=timeout,
        task=task,
    )
    _store_operation(_RUNNING_COMMANDS, op)
    return _operation_state(command_id)


async def _run_command_operation_and_wait(
    command: str, *, path: str | None, suppress_broadcast: bool, timeout: float, ctx: SupportsSessionId
) -> ToolResult:
    """Start a tracked command operation and wait for its terminal state.

    The command itself runs in a tracked asyncio task, allowing the MCP server
    to continue processing other requests. This specific caller waits until
    that task reaches a terminal state before returning its ToolResult.
    """
    started_state: CommandState = _start_command_operation(
        command, path=path, suppress_broadcast=suppress_broadcast, timeout=timeout, ctx=ctx
    )
    op: CommandOperation | None = _get_operation(_RUNNING_COMMANDS, started_state.command_id)
    if op is None:
        return _default_tool_result(started_state.command_id)

    await op.task

    final_state = _operation_state_and_archive_if_done(started_state.command_id)
    return _command_tool_result(final_state)


async def _send_command(
    command, *, path=None, suppress_broadcast=False, timeout=10.0, ctx: SupportsSessionId
) -> CommandResult:
    state = await _get_state_for_session(ctx.session_id)

    try:
        output: CommandExecutionResult = await state.run_command(
            command=command, suppress_broadcast=not suppress_broadcast, path=path, timeout=timeout
        )
        return CommandResult(
            status=_configure_status(output.status),
            command=output.status.command if output.status and output.status.command else command,
            exit_code=output.status.code if output.status and output.status.code is not None else 0,
            suppress_broadcast=suppress_broadcast,
            path=path,
            timeout=timeout,
            output=output.output,
        )
    except Exception as e:  # noqa: BLE001
        return CommandResult(
            status="unknown_error",
            command=command,
            exit_code=1,
            suppress_broadcast=suppress_broadcast,
            path=path,
            timeout=timeout,
            output=str(e),
        )


# TODO
#   Handle edge cases where the session (referenced by session_id) is referencing
#   the wrong tab/session (where there is no/the wrong selection)
@mcp.tool(title="Get Terminal Selection", description="Retrieve the current selection from the user's terminal.")
async def get_selection(ctx: Context) -> str:
    """Get the current selection from the user's terminal.

    If the current session does not have a selection, all selections from other
    sessions will be returned if available.

    :return: The currently selected text in the terminal.
    :rtype: `str`
    """
    state = await _get_state_for_session(ctx.session_id)
    selection = await state.get_selection()

    logger.debug({
        "context": "get_selection tool",
        "session_id": ctx.session_id,
        "client_id": ctx.client_id,
        "iterm_session_id": state.session.session_id,
        "selection": selection,
    })

    return selection


@mcp.tool(title="Send Escape Sequence", description="Send an escape sequence to the user's terminal.")
async def sendEscapeSequence(
    ctx: Context, sequence: list[HexCodeKey], broadcast: bool = False, timeout: float = 2.0, wait: bool = False
):
    """Send one or more escape/control sequences to the session.

    Each argument may be a :obj:`HexCodeKey` or a raw string.

    The sequence elements are concatenated in order, so
    ``send_escape_sequence(["ESC", "B"])`` sends ``"\\x1bb"``.

    :param sequence: List of :obj:`HexCodeKey`, and/or raw strings.
    :type sequence: `list[HexCodeKey]`
    :param broadcast: If `False`, suppress broadcast to other sessions.
    :type broadcast: `bool`, optional, default=`False`
    :param timeout: Seconds to wait when ``wait=True``.
    :type timeout: `float`, optional, default=2.0
    :param wait: If `False`, return immediately after writing. If `True`,
        wait for a prompt/command event or terminal content change.
    :type wait: `bool`, optional, default=`False`

    :returns: `True` if written, or if a response/change was detected when waiting.
    :rtype: `bool`
    """

    state = await _get_state_for_session(ctx.session_id)
    result = await state.send_escape_sequence(*sequence, broadcast=broadcast, timeout=timeout, wait=wait)

    logger.debug({
        "context": "sendEscapeSequence tool",
        "session_id": ctx.session_id,
        "client_id": ctx.client_id,
        "iterm_session_id": state.session.session_id,
        "sequence": sequence,
        "result": result,
    })

    return result


# TODO: ...
# @mcp.resource("resource://sendEscapeSequence")
# async def send_escape_sequence_resource(ctx: Context) -> None:
#     """Resource endpoint for the sendEscapeSequence tool."""


@mcp.tool
async def get_screenshot(ctx: Context) -> ToolResult:
    """Get a screenshot of the terminal in its current state.

    :return: A ToolResult containing the screenshot.
    :rtype: ToolResult
    """

    state = await _get_state_for_session(ctx.session_id)
    result = await state.get_screenshot()
    image_content: ImageContent = ImageContent(type="image", mime_type="image/png", data=result.base64_data)

    return ToolResult(content=[image_content])


@mcp.tool(title="Send Command", description="Send a command to the user's terminal.")
async def send_command(
    ctx: Context, command: str, path: str | None = None, suppress_broadcast: bool = False, timeout: float = 5.0
) -> ToolResult:
    """Send a command to the user's terminal and return the output.

    For commands that may hang or need lifecycle control, prefer:
    start_command -> get_command_status -> cancel_command/resend_command.

    :param command: The command to run in the user's terminal.
    :type command: `str`
    :param path: The working directory in which to run the command.
    :type path: `str | None`, default=None
    :param suppress_broadcast: Whether to suppress broadcasting.
    :type suppress_broadcast: `bool`, default=False
    :param timeout: The maximum amount of time to wait between terminal content updates.
        If the timeout is reached and the terminal contents HAVE NOT updated, it is timed out.
        If the timeout is reached and the terminal contents HAVE updated, the timeout is reset
        and the process continues to monitor for command completion.
    :type timeout: `float`, default=5.0

    :return: The completed command result.
    :rtype: :class:`ToolResult`
    """

    return await _run_command_operation_and_wait(
        command, path=path, suppress_broadcast=suppress_broadcast, timeout=timeout, ctx=ctx
    )


# @mcp.tool(title="Cancel Command", description="Cancel a running terminal command.")
# async def cancel_command(ctx: Context, command_id: str | None = None) -> CommandState:
#     """Cancel either one or all running commands.

#     ---

#     :param command_id: The ID of the running command. If `None`, cancels all running commands
#     :type command_id: `str | None`, default=None
#     :return: State returned by command lifecycle/control tools.
#     :rtype: :class:`CommandState`
#     """

#     command_id_is_nullish = command_id is not None and (
#         bool(command_id.strip()) is False or command_id.strip().lower() in {"none", "null", "0"}
#     )
#     if command_id is None or command_id_is_nullish:
#         cmd_ids = _iter_command_ids(_RUNNING_COMMANDS)

#         for cmd_id in cmd_ids:
#             await cancel_command(ctx, cmd_id)

#         return CommandState(
#             command=None,
#             session_id=ctx.session_id,
#             broadcast=False,
#             path=None,
#             timeout=None,
#             command_id=", ".join(cmd_ids),
#             status="cancelled",
#             output=f"{len(cmd_ids)} running commands have been cancelled.",
#             is_done=True,
#         )

#     op = _get_operation(_RUNNING_COMMANDS, command_id)

#     if op is None:
#         return _operation_state(command_id)

#     if not op.task.done():
#         await _interrupt_terminal(broadcast=op.broadcast, session_id=op.session_id)
#         op.task.cancel()

#         with suppress(asyncio.CancelledError):
#             await op.task

#     return _operation_state_and_archive_if_done(command_id)


@logger.catch
def main() -> None:
    try:
        asyncio.run(mcp.run_stdio_async(log_level="DEBUG"))
    except KeyboardInterrupt:
        logger.debug("Keyboard interrupt received, exiting.")
        sys.exit(0)
    except Exception as e:
        logger.exception("An unexpected error occurred", exc_info=e)
        sys.exit(1)


if __name__ == "__main__":
    main()
