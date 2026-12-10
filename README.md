# jos_panda_mcp

An MCP server that lets an AI assistant (Claude Code, or any MCP client) **see and drive
the running JOS Compositor's user interface**: run Python inside the app, take screenshots
of any panel, list widgets, and send mouse and key events to them. It was made to develop
and test node editor tweaks (jos_panda_nodeTweaks is one) by
trying them in the real app.

It complements the `jos-mcp` server that ships with JOS: that one edits the graph (nodes,
parameters, renders); this one does what it can't, the UI side.

| Tool | What it does |
|---|---|
| `jos_ui_status` | Checks the bridge is reachable: the app's process id, project and node count. |
| `jos_exec` | Runs Python inside JOS on its UI thread, as the Script Editor does (`jos`, PySide6 and a few helpers ready). Returns the printed output and the value of a final expression. |
| `jos_screenshot` | A PNG of the main window or any widget (`nodegraph`, a class or object name), with how its pixels map to widget coordinates. |
| `jos_widgets` | The app's widgets: Qt class, base classes, object name, size, position. |
| `jos_mouse` | Click, double click, drag, or press / move / release, with modifiers, on a widget (a scroll area such as the node editor gets them on its viewport). |
| `jos_key` | A key tapped, pressed or released (held while clicking), with auto-repeat if wanted. |

## How it works

Two parts:

```
jos_devbridge/menu.py    a JOS plugin: a small server inside the app (Qt, main thread)
jos_ui_mcp.py            the MCP server (stdio) the AI client starts; talks to the plugin
```

The plugin listens on `127.0.0.1` only (port 8799, or a free one if it's taken; set
`JOS_DEVBRIDGE_PORT` to choose). It makes a random token each time JOS starts and writes
the port and token to `~/.cache/jos_devbridge/session.json` (readable by your user only on
Linux and macOS); requests without that token are refused. `jos_ui_mcp.py` reads the file
on every call, so it follows JOS restarts. Plain Python 3.9+, standard library only.

**Security:** `jos_exec` runs any Python in JOS, and through it anything your user account
can do. The bridge only listens on this machine and needs the token, but any program
running as your user can read the token. Install it on machines you control, for
development, not on shared machines or render nodes.

## Install

### 1. The plugin

Put (or symlink) the `jos_devbridge` folder in JOS's user plugin folder, and restart JOS:

- Linux: `~/.local/share/Jungle of Sharks/JOS Compositor/plugins/`
- Windows: `%APPDATA%\Jungle of Sharks\JOS Compositor\plugins\`

```sh
# Linux, from this repository's folder
mkdir -p ~/.local/share/"Jungle of Sharks/JOS Compositor/plugins"
ln -s "$PWD/jos_devbridge" ~/.local/share/"Jungle of Sharks/JOS Compositor/plugins/jos_devbridge"
```

```powershell
# Windows (PowerShell), from this repository's folder: a copy
$plugins = "$env:APPDATA\Jungle of Sharks\JOS Compositor\plugins"
New-Item -ItemType Directory -Force $plugins | Out-Null
Copy-Item -Recurse jos_devbridge $plugins
```

To see the plugin folder on any system, run this in JOS's Script Editor:

```python
from PySide6 import QtCore
print(QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.AppDataLocation) + "/plugins")
```

JOS's console shows `jos_devbridge: listening on 127.0.0.1:8799` once it runs.

### 2. The MCP server

Register `jos_ui_mcp.py` with your MCP client. For Claude Code, from your project:

```sh
claude mcp add jos-ui -- python3 /path/to/jos_panda_mcp/jos_ui_mcp.py
```

or in the project's `.mcp.json`, next to JOS's own server:

```json
{
  "mcpServers": {
    "jos": {
      "command": "/path/to/JOS_Compositor/jos-mcp",
      "args": ["--app"]
    },
    "jos-ui": {
      "command": "python3",
      "args": ["/path/to/jos_panda_mcp/jos_ui_mcp.py"]
    }
  }
}
```

On Windows use `python` (or `py`) and a Windows path. Restart the client, start JOS, and
ask it to call `jos_ui_status`.

## Notes for whoever drives it

- **Never keep a `QGraphicsItem` between calls.** The node editor's scene items aren't
  QObjects: JOS rebuilds them when the graph changes, and touching a stale one crashes
  JOS. The bridge deletes such globals after every `jos_exec`; write probes inside
  functions anyway.
- Synthetic key events reach widgets but not menu shortcuts (`QAction`s): to undo, trigger
  the Edit menu's Undo action (`jos_exec`) instead of sending Ctrl+Z.
- Keep widget wrappers referenced (the helpers do): shiboken invalidates child wrappers
  when their parent's wrapper is garbage collected ("Internal C++ object already deleted").
- Events are sent inside the app, so they work on Wayland, where tools such as xdotool
  can't reach the app.

## License

[MIT](LICENSE). JOS Compositor itself is Jungle of Sharks' software under its own license;
this tool is not affiliated with or endorsed by Jungle of Sharks.
