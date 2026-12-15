"""Desktop notifications for Run-tab runs (T-252, F-12).

When a run started from this FreeCAD session finishes, fails, is stopped or
needs the operator, one line is shown:

1. Qt's QSystemTrayIcon.showMessage when a system tray is available;
2. else the freedesktop D-Bus notification service through QtDBus:
   org.freedesktop.Notifications.Notify first, then the desktop portal's
   org.freedesktop.portal.Notification.AddNotification (the route a snap is
   allowed to use; PySide6 cannot marshal Notify's UINT32 replaces_id, so
   GNOME refuses Notify from PySide with InvalidArgs);
3. else only the Run tab's status line.

Runs shorter than MIN_RUN_S give no notification, and the Run tab's
'Notify when runs finish' setting (core/settings.py 'notify_runs', default
on) turns them off. Qt is imported lazily; the routing is injectable so the
tests run without a tray or a bus. OPTIFEM_NOTIFY_LOG names a JSON-lines
file every call is appended to (evidence; nothing else reads it).
"""

import json
import os
import time

APP_NAME = "OptiFEM"
MIN_RUN_S = 60.0
TIMEOUT_MS = 10000
DBUS_TIMEOUT_MS = 1500
DASH = " — "
KINDS = ("finished", "failed", "stopped", "needs")
FDO = ("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
       "org.freedesktop.Notifications")
PORTAL = ("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
          "org.freedesktop.portal.Notification")
STAGE_WORDS = {"optimize": "optimization", "full": "run to report",
               "chain": "run to report"}


def _mass(value):
    try:
        return "%.3g kg" % float(value)
    except (TypeError, ValueError):
        return None


def results_bits(optimization):
    """'5 feasible, best 4.85 kg' from optimization.json (or '')."""
    optimization = optimization or {}
    bits = []
    feasible = optimization.get("feasible_count")
    if feasible is None:
        rows = optimization.get("candidates_scored") or optimization.get("pareto")
        if isinstance(rows, list):
            feasible = sum(1 for row in rows if isinstance(row, dict)
                           and row.get("feasible", True))
    if feasible is not None:
        bits.append("%d feasible" % int(feasible))
    chosen = optimization.get("chosen") or {}
    best = _mass(chosen.get("mass_kg"))
    if best:
        bits.append("best %s" % best)
    elif optimization.get("status") == "no_feasible_design":
        bits.append("no feasible design")
    return ", ".join(bits)


def message_text(kind, stage=None, detail=None):
    """One notification line.

    finished: 'OptiFEM: optimization finished — 5 feasible, best 4.85 kg'
    failed:   'OptiFEM: run failed — export (see Run tab)'
    stopped:  'OptiFEM: run stopped — optimize (Resume continues)'
    needs:    'OptiFEM: needs you — offload agent not running (see Run tab)'
    """
    stage = str(stage or "run")
    if kind == "finished":
        what = STAGE_WORDS.get(stage, stage)
        text = "%s: %s finished" % (APP_NAME, what)
        if detail:
            text += DASH + str(detail)
    elif kind == "failed":
        text = "%s: run failed%s%s (see Run tab)" % (APP_NAME, DASH, stage)
    elif kind == "stopped":
        text = "%s: run stopped%s%s (Resume continues)" % (APP_NAME, DASH, stage)
    elif kind == "needs":
        text = "%s: needs you%s%s (see Run tab)" % (APP_NAME, DASH,
                                                  detail or "the run is waiting")
    else:
        raise ValueError("unknown notification kind %r" % (kind,))
    return " ".join(text.split())


def should_notify(enabled, started_epoch, now=None, min_run_s=MIN_RUN_S):
    """(yes, reason): only runs started from this session, at least
    min_run_s long, with the setting on."""
    if not enabled:
        return False, "setting off"
    if not started_epoch:
        return False, "not started from this FreeCAD session"
    now = time.time() if now is None else float(now)
    duration = now - float(started_epoch)
    if duration < float(min_run_s):
        return False, "run shorter than %d s (%.0f s)" % (min_run_s, duration)
    return True, "run %.0f s" % duration


def _qt():
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
    except Exception:  # pragma: no cover - PySide2 hosts
        from PySide2 import QtCore, QtGui, QtWidgets
    return QtCore, QtGui, QtWidgets


def tray_available():
    try:
        _QtCore, _QtGui, QtWidgets = _qt()
        return bool(QtWidgets.QSystemTrayIcon.isSystemTrayAvailable())
    except Exception:
        return False


def default_icon_path():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, "resources", "icons", "optifem.svg")


class _Tray:
    """One QSystemTrayIcon, shown while a message is up."""

    def __init__(self, icon_path=None):
        QtCore, QtGui, QtWidgets = _qt()
        self.QtCore = QtCore
        self.icon = QtWidgets.QSystemTrayIcon()
        path = icon_path or default_icon_path()
        if os.path.isfile(path):
            self.icon.setIcon(QtGui.QIcon(path))
        self.icon.setToolTip(APP_NAME)

    def show(self, text):
        _QtCore, _QtGui, QtWidgets = _qt()
        self.icon.show()
        self.icon.showMessage(APP_NAME, text, QtWidgets.QSystemTrayIcon.Information,
                              TIMEOUT_MS)
        self.QtCore.QTimer.singleShot(TIMEOUT_MS + 5000, self.icon.hide)
        return True, "QSystemTrayIcon.showMessage"


def _dbus_call(bus, QtDBus, target, method, args):
    message = QtDBus.QDBusMessage.createMethodCall(target[0], target[1], target[2],
                                                   method)
    message.setArguments(list(args))
    reply = bus.call(message, QtDBus.QDBus.CallMode.Block, DBUS_TIMEOUT_MS)
    if reply.type() == QtDBus.QDBusMessage.MessageType.ErrorMessage:
        return False, "%s: %s" % (reply.errorName(), reply.errorMessage())
    return True, "%s.%s" % (target[2], method)


def dbus_send(text, icon_path=None):
    """Send one line through QtDBus; (ok, detail). Notify first, then the
    portal; never raises."""
    try:
        try:
            from PySide6 import QtCore, QtDBus
        except Exception:  # pragma: no cover - PySide2 hosts
            from PySide2 import QtCore, QtDBus
    except Exception as exc:
        return False, "QtDBus unavailable: %s" % exc
    try:
        bus = QtDBus.QDBusConnection.sessionBus()
        if not bus.isConnected():
            return False, "no D-Bus session bus"
    except Exception as exc:
        return False, "no D-Bus session bus: %s" % exc
    errors = []
    try:
        actions = QtDBus.QDBusArgument()
        actions.beginArray(QtCore.QMetaType(QtCore.QMetaType.Type.QString))
        actions.endArray()
        ok, detail = _dbus_call(bus, QtDBus, FDO, "Notify",
                                [APP_NAME, 0, icon_path or "", APP_NAME, text, actions,
                                 {}, TIMEOUT_MS])
        if ok:
            return True, detail
        errors.append(detail)
    except Exception as exc:
        errors.append("Notify: %s" % exc)
    try:
        ident = "optifem-%d" % int(time.time() * 1000)
        ok, detail = _dbus_call(bus, QtDBus, PORTAL, "AddNotification",
                                [ident, {"title": APP_NAME, "body": text}])
        if ok:
            return True, detail
        errors.append(detail)
    except Exception as exc:
        errors.append("AddNotification: %s" % exc)
    return False, "; ".join(errors)


class Notifier:
    """Routes one line to the tray, D-Bus, or the status line only.

    tray_check() -> bool, tray_show(text) -> (ok, detail),
    dbus(text) -> (ok, detail) and status(text) are injectable; every call
    is kept in .calls (and appended to OPTIFEM_NOTIFY_LOG when set)."""

    def __init__(self, tray_check=None, tray_show=None, dbus=None, status=None,
                 log_path=None, icon_path=None):
        self.tray_check = tray_check or tray_available
        self._tray_show = tray_show
        self.dbus = dbus or (lambda text: dbus_send(text, icon_path))
        self.status = status
        self.icon_path = icon_path
        self.log_path = log_path if log_path is not None else os.environ.get(
            "OPTIFEM_NOTIFY_LOG")
        self.tray = None
        self.calls = []

    def _show_tray(self, text):
        if self._tray_show is not None:
            return self._tray_show(text)
        if self.tray is None:
            self.tray = _Tray(self.icon_path)
        return self.tray.show(text)

    def route(self):
        try:
            return "tray" if self.tray_check() else "dbus"
        except Exception:
            return "dbus"

    def notify(self, text, kind=None):
        """Show text; returns {route, ok, detail, text}. route 'status' when
        neither the tray nor D-Bus took it."""
        route = self.route()
        ok, detail = False, ""
        if route == "tray":
            try:
                ok, detail = self._show_tray(text)
            except Exception as exc:
                ok, detail = False, "tray failed: %s" % exc
            if not ok:
                route = "dbus"
        if route == "dbus":
            try:
                ok, detail = self.dbus(text)
            except Exception as exc:
                ok, detail = False, "D-Bus failed: %s" % exc
            if not ok:
                route = "status"
        if route == "status" and self.status is not None:
            try:
                self.status(text)
            except Exception:
                pass
        entry = {"epoch": round(time.time(), 3), "kind": kind, "route": route,
                 "ok": bool(ok), "detail": detail, "text": text}
        self.calls.append(entry)
        if self.log_path:
            try:
                with open(self.log_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry) + "\n")
            except OSError:
                pass
        return entry


__all__ = ["APP_NAME", "MIN_RUN_S", "KINDS", "results_bits", "message_text",
           "should_notify", "tray_available", "dbus_send", "Notifier"]
