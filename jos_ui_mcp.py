#!/usr/bin/env python3
"""MCP server (stdio) for the running JOS Compositor's UI, through the jos_devbridge plugin.

Complements the bundled `jos-mcp --app` (graph work: nodes, params, renders).
This one does what that one can't: run Python inside the app, screenshot
widgets, list widgets, and send mouse and key events to them (for testing
node editor behaviour).

Stdlib only (Python 3.9+). It reads the bridge's port and token from
~/.cache/jos_devbridge/session.json on every call, so it survives JOS restarts.
"""
import json
import os
import socket
import sys

SESSION_FILE = os.path.join(os.path.expanduser("~"), ".cache", "jos_devbridge", "session.json")
PROTOCOL = "2025-06-18"

TARGET = {"type": "string",
          "description": "Widget: 'main' (main window), 'nodegraph' (the node editor), 'focus', "
                         "or a Qt class / objectName substring (the visible, largest match wins)."}
MODS = {"type": "array", "items": {"type": "string", "enum": ["shift", "ctrl", "alt", "meta"]}}

TOOLS = [
    {"name": "jos_ui_status",
     "description": "Check that the JOS dev bridge is reachable; returns the app's pid, project path and node count.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "jos_exec",
     "description": "Run Python inside the running JOS app, on its UI thread (as the Script Editor). "
                    "`jos`, QtCore, QtGui, QtWidgets, shiboken6 and Qt are imported; helpers main_window(), "
                    "resolve(target), all_widgets(), describe(w), class_chain(w). Globals persist between calls. "
                    "Returns printed output and the repr of a final expression.",
     "inputSchema": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}},
    {"name": "jos_screenshot",
     "description": "Screenshot a widget of the running JOS (default the main window). The text says how image "
                    "pixels map to widget coordinates, which jos_mouse takes.",
     "inputSchema": {"type": "object", "properties": {
         "target": TARGET,
         "max_size": {"type": "integer", "description": "Longest side in pixels (default 1600)."}}}},
    {"name": "jos_widgets",
     "description": "List the app's widgets: Qt class, base classes, objectName, size, global position, visibility.",
     "inputSchema": {"type": "object", "properties": {
         "filter": {"type": "string", "description": "Class or objectName substring."},
         "visible_only": {"type": "boolean"},
         "limit": {"type": "integer"}}}},
    {"name": "jos_mouse",
     "description": "Send mouse events to a widget, in its own logical pixel coordinates (0,0 its top-left). "
                    "A scroll area (the node editor) gets them on its viewport, as Qt delivers them. Actions: click, "
                    "double_click, drag (x,y to x2,y2 in 'steps' moves, button held), or press / move / release "
                    "separately (a move after a press holds the button).",
     "inputSchema": {"type": "object", "properties": {
         "target": TARGET,
         "action": {"type": "string", "enum": ["click", "double_click", "drag", "press", "move", "release"]},
         "x": {"type": "number"}, "y": {"type": "number"},
         "x2": {"type": "number"}, "y2": {"type": "number"},
         "steps": {"type": "integer"},
         "button": {"type": "string", "enum": ["left", "right", "middle"]},
         "modifiers": MODS}, "required": ["action", "x", "y"]}},
    {"name": "jos_key",
     "description": "Send a key to a widget (default the node editor, which is focused first): 'tap' (press and "
                    "release), or 'press' / 'release' separately, to hold a key while clicking. "
                    "key is a Qt key sequence: 'D', 'Delete', 'Tab', 'Ctrl+Z'. autorepeat sends that many "
                    "auto-repeat events while pressed.",
     "inputSchema": {"type": "object", "properties": {
         "target": TARGET,
         "key": {"type": "string"},
         "action": {"type": "string", "enum": ["tap", "press", "release"]},
         "modifiers": MODS,
         "autorepeat": {"type": "integer"},
         "text": {"type": "string"},
         "focus": {"type": "boolean"}}, "required": ["key"]}},
]

COMMANDS = {"jos_ui_status": "ping", "jos_exec": "exec", "jos_screenshot": "screenshot",
            "jos_widgets": "widgets", "jos_mouse": "mouse", "jos_key": "key"}


def bridge(cmd, args, timeout=300):
    try:
        with open(SESSION_FILE) as f:
            session = json.load(f)
    except OSError:
        raise RuntimeError("JOS dev bridge isn't running: no %s. Start JOS with the jos_devbridge plugin "
                           "(or run its menu.py in the Script Editor)." % SESSION_FILE)
    try:
        sock = socket.create_connection(("127.0.0.1", session["port"]), timeout=timeout)
    except OSError as e:
        raise RuntimeError("can't reach the JOS dev bridge on port %s (%s): is JOS running?" % (session["port"], e))
    with sock:
        sock.sendall((json.dumps({"token": session["token"], "cmd": cmd, "args": args}) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(1 << 20)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data.decode())
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error", "unknown error"))
    return reply["result"]


def call_tool(name, args):
    result = bridge(COMMANDS[name], args)
    if name == "jos_screenshot":
        png = result.pop("png_base64")
        text = ("%s %r: widget %dx%d, image %dx%d; widget px = image px x %.4f"
                % (result["widget"]["class"], result["widget"]["object_name"],
                   result["widget_size"][0], result["widget_size"][1],
                   result["image_size"][0], result["image_size"][1], result["widget_per_image_px"]))
        return [{"type": "image", "data": png, "mimeType": "image/png"}, {"type": "text", "text": text}]
    if name == "jos_exec":
        text = result["output"]
        if result["result"] is not None:
            text += ("\n" if text and not text.endswith("\n") else "") + result["result"]
        return [{"type": "text", "text": text or "(no output)"}]
    return [{"type": "text", "text": json.dumps(result, indent=1)}]


def respond(msg_id, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:  # a notification
            continue
        if method == "initialize":
            respond(msg_id, {
                "protocolVersion": msg.get("params", {}).get("protocolVersion", PROTOCOL),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "jos-ui", "version": "0.1.0"},
                "instructions": "Drives the running JOS Compositor's UI (Python, screenshots, mouse and keys). "
                                "For graph edits prefer the 'jos' server (jos-mcp --app)."})
        elif method == "tools/list":
            respond(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = msg.get("params", {})
            name = params.get("name")
            if name not in COMMANDS:
                respond(msg_id, error={"code": -32602, "message": "unknown tool %r" % name})
                continue
            try:
                respond(msg_id, {"content": call_tool(name, params.get("arguments") or {})})
            except Exception as e:
                respond(msg_id, {"content": [{"type": "text", "text": str(e)}], "isError": True})
        elif method == "ping":
            respond(msg_id, {})
        else:
            respond(msg_id, error={"code": -32601, "message": "method not found: %s" % method})


if __name__ == "__main__":
    main()
