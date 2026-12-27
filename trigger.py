"""
flstudio MCP server entry point.

The code lives in fl_bridge.py (the MIDI/SysEx link to FL Studio), flp.py (reads
saved projects), audio.py (reads audio files) and fl_tools.py (the tools). The reload_server
tool re-imports them from disk and tells the client the tool list changed, so code changes
take effect without restarting the Claude app. Only changes to this file need a full restart.
"""
import importlib
import os
import py_compile
import traceback

import anyio
import anyio.to_thread
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.stdio import stdio_server

import audio
import fl_bridge
import fl_tools
import flp

MODULES = (fl_bridge, flp, audio, fl_tools)  # in the order to reload them: fl_tools uses the others
mcp = FastMCP("flstudio")
_registered_tools = []

def register_tools():
    """(Re)register every tool in fl_tools.TOOLS, replacing the previous set"""
    for name in _registered_tools:
        mcp.remove_tool(name)
    _registered_tools.clear()
    for fn in fl_tools.TOOLS:
        mcp.add_tool(fn)
        _registered_tools.append(fn.__name__)

@mcp.tool()
async def reload_server(ctx: Context) -> str:
    """
    Reload fl_bridge.py, flp.py, audio.py, fl_tools.py and FL's mcp_handlers.py after editing them (no restart).
    Ports and the FL log are kept; a syntax error reloads nothing. New tools, changed
    parameters, trigger.py and device_test.py still need an app restart / reload in FL.
    """
    for module in MODULES:
        try:
            py_compile.compile(module.__file__, doraise=True)
        except py_compile.PyCompileError as e:
            return f"Not reloaded, nothing changed: {module.__name__} has an error.\n{e.msg}"
    old_tools = set(_registered_tools)
    try:
        for module in MODULES:
            importlib.reload(module)
    except Exception as e:
        return f"Reload failed, the previous tools are still active: {type(e).__name__}: {e}"
    register_tools()
    await ctx.session.send_tool_list_changed()
    added = sorted(set(_registered_tools) - old_tools)
    removed = sorted(old_tools - set(_registered_tools))
    # fl_tools.after_reload also reloads the FL Studio script's request handlers
    hook = getattr(fl_tools, "after_reload", None)
    hook_result = await anyio.to_thread.run_sync(hook) if hook else None
    return (f"Reloaded {len(_registered_tools)} tools."
            + (f" Added: {', '.join(added)}." if added else "")
            + (f" Removed: {', '.join(removed)}." if removed else "")
            + (f" {hook_result}" if hook_result else ""))

register_tools()

async def main():
    # FastMCP's stdio runner, but advertising tools.listChanged so the client
    # re-reads the tool list when reload_server sends a list-changed notification
    async with stdio_server() as (read_stream, write_stream):
        await mcp._mcp_server.run(
            read_stream,
            write_stream,
            mcp._mcp_server.create_initialization_options(NotificationOptions(tools_changed=True)),
        )

if __name__ == "__main__":
    # os._exit skips Python's cleanup, which closes the MIDI ports: closing one while a message comes in
    # hangs for good (the message's callback waits for Python, and Python for the port)
    try:
        anyio.run(main)
    except BaseException:
        traceback.print_exc()
        os._exit(1)
    os._exit(0)
