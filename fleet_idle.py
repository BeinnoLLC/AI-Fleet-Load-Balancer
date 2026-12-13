"""Per-user-session idle helper (Windows). Runs at logon inside the customer session (Home and Pro alike) and
writes {ts, idle_s, fullscreen} every 5 s; the node agent (SYSTEM, session 0) cannot see session input itself."""
import ctypes
import json
import os
import sys
import time


def main() -> int:
    if os.name != "nt":
        print("windows only", file=sys.stderr)
        return 2
    from ctypes import wintypes

    class LII(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
    path = os.environ.get("FLEET_IDLE_FILE") or os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "OpenJevFleet", "idle", "idle.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    while True:
        lii = LII(); lii.cbSize = ctypes.sizeof(LII)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
        idle = (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000.0
        st = ctypes.c_int(0)  # QUERY_USER_NOTIFICATION_STATE: 2 busy(fullscreen), 3 D3D fullscreen (game), 4 presentation
        ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(st))
        tmp = path + ".tmp"
        json.dump({"ts": time.time(), "idle_s": round(idle, 1), "fullscreen": st.value in (2, 3, 4)}, open(tmp, "w"))
        os.replace(tmp, path)
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
