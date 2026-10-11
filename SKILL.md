---
name: "pyterm-mcp"
description: "CLI for the pyterm-mcp MCP server. Call tools, list resources, and get prompts."
---

# pyterm-mcp CLI

## Tool Commands

### get_selection

```bash
uv run --with fastmcp python src/pyterm_mcp/auto_cli.py call-tool get_selection
```

### send_command

Send a command to the user's terminal.

```bash
uv run --with fastmcp python src/pyterm_mcp/auto_cli.pycall-tool send_command --command <value> --path <value> --broadcast --timeout <value>
```

| Flag | Type | Required | Description |
|------|------|----------|-------------|
| `--command` | string | yes | The command to run in the user's terminal. |
| `--path` | string | no | The working directory in which to run the command. (JSON string) |
| `--broadcast` | boolean | no | Whether to broadcast the command to all users. |
| `--timeout` | number | no | The maximum amount of time to wait between terminal content updates. If the timeout is reached and the terminal contents HAVE NOT updated, it is timed out. If the timeout is reached and the terminal contents HAVE updated, the timeout is reset and the process continues waiting for command completion. |

### cancel_command

Cancel a running terminal command.

```bash
uv run --with fastmcp python src/pyterm_mcp/auto_cli.pycall-tool cancel_command --command-id <value>
```

| Flag | Type | Required | Description |
|------|------|----------|-------------|
| `--command-id` | string | no | The ID of the running command. If `None`, cancels all running commands (JSON string) |

## Utility Commands

```bash
uv run --with fastmcp python src/pyterm_mcp/auto_cli.pylist-tools
uv run --with fastmcp python src/pyterm_mcp/auto_cli.pylist-resources
uv run --with fastmcp python src/pyterm_mcp/auto_cli.pyread-resource <uri>
uv run --with fastmcp python src/pyterm_mcp/auto_cli.pylist-prompts
uv run --with fastmcp python src/pyterm_mcp/auto_cli.pyget-prompt <name> [key=value ...]
```
