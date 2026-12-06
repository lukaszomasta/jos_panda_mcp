"""JOS dev bridge: lets an MCP client (jos_ui_mcp.py) drive the running app's UI.

Runs a small server inside JOS on 127.0.0.1 (port 8799, or a free one) that
speaks one JSON object per line. Each request carries a token, and the server
answers only with that token. The port and token are written to
~/.cache/jos_devbridge/session.json (mode 600) for jos_ui_mcp.py to read.

Commands: ping, exec (Python in the app), widgets, screenshot, mouse, key.
All run on the Qt main thread, the same way the Script Editor runs scripts.

Install: put (or symlink) this folder in JOS's user plugin folder and restart JOS
(see README.md). To start it in a running JOS without restarting, run this file in
the Script Editor:
    exec(open("<plugin folder>/jos_devbridge/menu.py").read())
Running it again restarts the server, with the new code.
"""
import base64
import contextlib
import io
import json
import os
import secrets
import sys
import traceback

import jos

PORT = int(os.environ.get("JOS_DEVBRIDGE_PORT", "8799"))
SESSION_FILE = os.path.join(os.path.expanduser("~"), ".cache", "jos_devbridge", "session.json")


def _start():
    from PySide6 import QtCore, QtGui, QtNetwork, QtWidgets
    import shiboken6

    Qt = QtCore.Qt

    # ---------------------------------------------------------------- widgets
    # Shiboken invalidates child wrappers (from findChildren) when their parent's
    # wrapper is garbage collected, so the wrappers of the windows we search stay
    # referenced here: otherwise a widget found a moment ago reads as deleted.
    keep_alive = {"main": None, "tops": []}

    def main_window():
        if keep_alive["main"] is None or not shiboken6.isValid(keep_alive["main"]):
            keep_alive["main"] = shiboken6.wrapInstance(jos.main_window(), QtWidgets.QMainWindow)
        return keep_alive["main"]

    def all_widgets():
        keep_alive["tops"] = QtWidgets.QApplication.topLevelWidgets()
        seen, out = set(), []
        for top in keep_alive["tops"]:
            for w in [top] + top.findChildren(QtWidgets.QWidget):
                if not shiboken6.isValid(w):
                    continue
                key = shiboken6.getCppPointer(w)[0]
                if key not in seen:
                    seen.add(key)
                    out.append(w)
        return out

    def class_chain(w):
        chain, mo = [], w.metaObject()
        while mo is not None:
            chain.append(mo.className())
            mo = mo.superClass()
        return chain

    def describe(w):
        g = w.geometry()
        top_left = w.mapToGlobal(QtCore.QPoint(0, 0))
        return {
            "class": w.metaObject().className(),
            "bases": class_chain(w)[1:4],
            "object_name": w.objectName(),
            "visible": w.isVisible(),
            "size": [g.width(), g.height()],
            "global_pos": [top_left.x(), top_left.y()],
            "window_title": w.windowTitle() if w.isWindow() else "",
            "graphics_view": isinstance(w, QtWidgets.QGraphicsView),
        }

    def resolve(target):
        """'main', 'nodegraph', 'focus', or a class/objectName substring.
        Among matches, the visible one with the largest area wins."""
        target = (target or "main").strip()
        if target == "main":
            return main_window()
        if target == "focus":
            w = QtWidgets.QApplication.focusWidget()
            if w is None:
                raise RuntimeError("no widget has focus")
            return w
        needle = "NodeGraphView" if target == "nodegraph" else target
        def rank(w):
            try:
                if needle in w.metaObject().className() or (w.objectName() and needle in w.objectName()):
                    return (w.isVisible(), w.width() * w.height())
            except RuntimeError:  # deleted on the C++ side meanwhile
                pass
            return None

        ranked = [(r, w) for w in all_widgets() for r in [rank(w)] if r is not None]
        if not ranked:
            raise RuntimeError("no widget matches %r" % target)
        ranked.sort(key=lambda rw: rw[0], reverse=True)
        return ranked[0][1]

    # ------------------------------------------------------------- python
    namespace = {"jos": jos, "QtCore": QtCore, "QtGui": QtGui, "QtWidgets": QtWidgets,
                 "shiboken6": shiboken6, "Qt": Qt}
    namespace.update(main_window=main_window, resolve=resolve, all_widgets=all_widgets,
                     describe=describe, class_chain=class_chain)

    def holds_graphics_item(value, depth=0):
        if isinstance(value, QtWidgets.QGraphicsItem):
            return True
        if depth < 2 and isinstance(value, (list, tuple, set, frozenset)):
            return any(holds_graphics_item(v, depth + 1) for v in value)
        if depth < 2 and isinstance(value, dict):
            return any(holds_graphics_item(v, depth + 1) for v in value.values())
        return False

    def drop_graphics_items(ns):
        """QGraphicsItems aren't QObjects: a wrapper kept past a graph change points at freed
        memory, and touching it later crashes JOS. So no global keeps one between calls."""
        for k in [k for k, v in ns.items() if holds_graphics_item(v)]:
            del ns[k]

    def run_python(code):
        import ast
        out = io.StringIO()
        result = None
        tree = ast.parse(code, "<bridge>", "exec")
        last = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last = ast.Expression(tree.body.pop().value)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                exec(compile(tree, "<bridge>", "exec"), namespace)
                if last is not None:
                    value = eval(compile(last, "<bridge>", "eval"), namespace)
                    if value is not None:
                        result = repr(value)
                    value = None
        finally:
            drop_graphics_items(namespace)
        QtWidgets.QApplication.processEvents()
        return {"output": out.getvalue(), "result": result}

    # ------------------------------------------------------------- input
    BUTTONS = {"left": Qt.LeftButton, "right": Qt.RightButton, "middle": Qt.MiddleButton}
    MODS = {"shift": Qt.ShiftModifier, "ctrl": Qt.ControlModifier, "control": Qt.ControlModifier,
            "alt": Qt.AltModifier, "meta": Qt.MetaModifier}
    state = {"press_receiver": None}

    def modifiers(names):
        m = Qt.NoModifier
        for n in names or []:
            m |= MODS[n.lower()]
        return m

    def receiver_at(widget, pos):
        """The widget Qt would deliver a click to: a scroll area's viewport,
        else the deepest child under pos."""
        if isinstance(widget, QtWidgets.QAbstractScrollArea):
            vp = widget.viewport()
            return vp, QtCore.QPointF(vp.mapFrom(widget, pos.toPoint()))
        child = widget.childAt(pos.toPoint())
        if child is None:
            return widget, pos
        return child, QtCore.QPointF(child.mapFrom(widget, pos.toPoint()))

    def send_mouse(receiver, kind, local, button, buttons, mods):
        glob = QtCore.QPointF(receiver.mapToGlobal(local.toPoint()))
        ev = QtGui.QMouseEvent(kind, local, glob, button, buttons, mods)
        QtWidgets.QApplication.sendEvent(receiver, ev)
        QtWidgets.QApplication.processEvents()

    def mouse(args):
        widget = resolve(args.get("target", "nodegraph"))
        action = args.get("action", "click")
        button = BUTTONS[args.get("button", "left")]
        mods = modifiers(args.get("modifiers"))
        p = QtCore.QPointF(float(args.get("x", 0)), float(args.get("y", 0)))
        E = QtCore.QEvent
        if action in ("click", "double_click", "press", "drag"):
            rcv, local = receiver_at(widget, p)
        elif state["press_receiver"] is not None and action in ("move", "release") and args.get("held", True):
            rcv, base = state["press_receiver"]
            local = QtCore.QPointF(rcv.mapFrom(base, p.toPoint()))
        else:
            rcv, local = receiver_at(widget, p)

        if action == "click":
            send_mouse(rcv, E.MouseButtonPress, local, button, button, mods)
            send_mouse(rcv, E.MouseButtonRelease, local, button, Qt.NoButton, mods)
        elif action == "double_click":
            send_mouse(rcv, E.MouseButtonPress, local, button, button, mods)
            send_mouse(rcv, E.MouseButtonRelease, local, button, Qt.NoButton, mods)
            send_mouse(rcv, E.MouseButtonDblClick, local, button, button, mods)
            send_mouse(rcv, E.MouseButtonRelease, local, button, Qt.NoButton, mods)
        elif action == "press":
            state["press_receiver"] = (rcv, widget)
            send_mouse(rcv, E.MouseButtonPress, local, button, button, mods)
        elif action == "move":
            held = button if state["press_receiver"] is not None else Qt.NoButton
            send_mouse(rcv, E.MouseMove, local, Qt.NoButton, held, mods)
        elif action == "release":
            send_mouse(rcv, E.MouseButtonRelease, local, button, Qt.NoButton, mods)
            state["press_receiver"] = None
        elif action == "drag":
            end = QtCore.QPointF(float(args["x2"]), float(args["y2"]))
            end_local = QtCore.QPointF(rcv.mapFrom(widget, end.toPoint()))
            steps = max(1, int(args.get("steps", 12)))
            send_mouse(rcv, E.MouseButtonPress, local, button, button, mods)
            for i in range(1, steps + 1):
                t = i / float(steps)
                q = local + (end_local - local) * t
                send_mouse(rcv, E.MouseMove, q, Qt.NoButton, button, mods)
            send_mouse(rcv, E.MouseButtonRelease, end_local, button, Qt.NoButton, mods)
        else:
            raise ValueError("unknown mouse action %r" % action)
        return {"receiver": rcv.metaObject().className(), "local": [local.x(), local.y()]}

    def key(args):
        widget = resolve(args.get("target", "nodegraph"))
        seq = QtGui.QKeySequence(args["key"])
        if seq.count() != 1:
            raise ValueError("give one key, like 'D', 'Delete', 'Tab' or 'Ctrl+Z'")
        combo = seq[0]
        k = combo.key()
        mods = combo.keyboardModifiers() | modifiers(args.get("modifiers"))
        text = args.get("text")
        if text is None:
            name = QtGui.QKeySequence(k).toString()
            text = name.lower() if len(name) == 1 and not (mods & ~Qt.ShiftModifier) else ""
            if text and (mods & Qt.ShiftModifier):
                text = text.upper()
        action = args.get("action", "tap")
        E = QtCore.QEvent
        if args.get("focus", True):
            widget.setFocus(Qt.OtherFocusReason)

        def send(kind, repeat=False):
            QtWidgets.QApplication.sendEvent(widget, QtGui.QKeyEvent(kind, k, mods, text, repeat))
            QtWidgets.QApplication.processEvents()

        if action in ("tap", "press"):
            send(E.KeyPress)
            for _ in range(int(args.get("autorepeat", 0))):
                send(E.KeyRelease, True)
                send(E.KeyPress, True)
        if action in ("tap", "release"):
            send(E.KeyRelease)
        return {"receiver": widget.metaObject().className(), "key": seq.toString()}

    # ------------------------------------------------------------- screenshot
    def screenshot(args):
        widget = resolve(args.get("target", "main"))
        QtWidgets.QApplication.processEvents()
        pix = widget.grab()
        logical_w, logical_h = widget.width(), widget.height()
        max_size = int(args.get("max_size", 1600))
        if max(pix.width(), pix.height()) > max_size:
            pix = pix.scaled(max_size, max_size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        buf = QtCore.QBuffer()
        buf.open(QtCore.QIODevice.WriteOnly)
        pix.save(buf, "PNG")
        return {"png_base64": base64.b64encode(bytes(buf.data())).decode("ascii"),
                "image_size": [pix.width(), pix.height()],
                "widget_size": [logical_w, logical_h],
                "widget_per_image_px": logical_w / float(pix.width()),
                "widget": describe(widget)}

    def widgets(args):
        needle = args.get("filter", "")
        visible_only = args.get("visible_only", True)
        out = []
        for w in all_widgets():
            if visible_only and not w.isVisible():
                continue
            d = describe(w)
            if needle and needle not in d["class"] and needle not in d["object_name"]:
                continue
            out.append(d)
        return {"count": len(out), "widgets": out[: int(args.get("limit", 200))]}

    handlers = {
        "ping": lambda a: {"app": "JOS Compositor", "project": jos.project_path(),
                           "nodes": len(jos.all_nodes()), "pid": os.getpid()},
        "exec": lambda a: run_python(a["code"]),
        "widgets": widgets,
        "screenshot": screenshot,
        "mouse": mouse,
        "key": key,
    }

    # ------------------------------------------------------------- server
    token = secrets.token_hex(16)
    server = QtNetwork.QTcpServer()
    if not server.listen(QtNetwork.QHostAddress(QtNetwork.QHostAddress.LocalHost), PORT):
        server.listen(QtNetwork.QHostAddress(QtNetwork.QHostAddress.LocalHost), 0)
    if not server.isListening():
        raise RuntimeError("couldn't listen: %s" % server.errorString())

    def handle(line):
        try:
            req = json.loads(line)
            if not secrets.compare_digest(str(req.get("token", "")), token):
                return {"ok": False, "error": "bad token"}
            result = handlers[req["cmd"]](req.get("args") or {})
            return {"ok": True, "result": result}
        except Exception:
            return {"ok": False, "error": traceback.format_exc()}

    def on_connection():
        while server.hasPendingConnections():
            sock = server.nextPendingConnection()
            buf = bytearray()

            def on_ready(sock=sock, buf=buf):
                buf.extend(bytes(sock.readAll()))
                while b"\n" in buf:
                    i = buf.index(b"\n")
                    line = bytes(buf[:i]).decode("utf-8")
                    del buf[: i + 1]
                    reply = json.dumps(handle(line)) + "\n"
                    sock.write(reply.encode("utf-8"))
                    sock.flush()

            sock.readyRead.connect(on_ready)
            sock.disconnected.connect(sock.deleteLater)

    server.newConnection.connect(on_connection)

    os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
    fd = os.open(SESSION_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"port": server.serverPort(), "token": token, "pid": os.getpid()}, f)
    return server


if jos.has_ui():
    _old = getattr(sys, "_jos_devbridge_server", None)
    if _old is not None:
        _old.close()
    try:
        sys._jos_devbridge_server = _start()
        print("jos_devbridge: listening on 127.0.0.1:%d" % sys._jos_devbridge_server.serverPort())
    except Exception:
        print("jos_devbridge failed to start:\n" + traceback.format_exc())
