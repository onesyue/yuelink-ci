"""Measure the packaged Linux application in a private Xvfb session."""

from __future__ import annotations

import json
import os
import platform
import runpy
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
# The pathname in /proc/PID/maps follows range, permissions, offset, device and inode.
_PROC_MAPS_PREFIX_FIELDS = 5
_FRAME_SECONDS = _LIMITS["DESKTOP_FRAME_INTERVAL_SECONDS"]
_START_SECONDS = _LIMITS["DESKTOP_WINDOW_TIMEOUT_SECONDS"]


def frame_stats(
    width: int, height: int, depth: int, data: bytes | bytearray
) -> dict[str, int]:
    """Sample the interior of a 24-bit Xvfb window. Ignore padding and decorations."""
    if width < 900 or height < 600 or depth != 24 or len(data) != width * height * 4:
        raise ValueError("unexpected window size or pixel layout")
    colors = Counter(
        bytes(data[offset : offset + 3])
        for y in range(65, height - 24, 4)
        for offset in range((y * width + 24) * 4, (y * width + width - 24) * 4, 16)
    )
    total = sum(colors.values())
    return {
        "colors": len(colors),
        "samples": total,
        "nonmodal": total - max(colors.values()),
    }


def populated(stats: dict[str, int]) -> bool:
    return (
        stats["colors"] >= _LIMITS["DESKTOP_MIN_FRAME_COLORS"]
        and 100 * stats["nonmodal"]
        >= stats["samples"] * _LIMITS["DESKTOP_MIN_NONMODAL_PERCENT"]
    )


def owned_window(pid: int, pids: list[int], title: str, can_close: bool) -> bool:
    return pids == [pid] and title == "YueLink" and can_close


def packaged_files(binary: Path) -> tuple[Path, ...]:
    library = binary.parent / "lib"
    return binary, library / "libapp.so", library / "libflutter_linux_gtk.so"


def mapped(binary: Path, paths: set[str]) -> bool:
    return all(str(path) in paths for path in packaged_files(binary))


def check_exit(code: int, visible: bool, children: list[int]) -> None:
    if code or visible or children:
        raise RuntimeError(
            f"unclean exit code={code} mapped={visible} remaining={children}"
        )


def remaining(appdir: Path, session: int) -> list[int]:
    result = []
    for exe in Path("/proc").glob("[0-9]*/exe"):
        pid = int(exe.parent.name)
        try:
            sid = os.getsid(pid)
            if exe.readlink().is_relative_to(appdir) or sid == session:
                result.append(pid)
        except (FileNotFoundError, ProcessLookupError):
            continue  # A process exited between readdir and readlink.
    return result


def measure(process: subprocess.Popen, appdir: Path) -> None:
    # python3-xlib is an Ubuntu runtime dependency, independent of policy tests.
    from Xlib import X, Xatom, display, error
    from Xlib.protocol import event

    connection = display.Display()
    root = connection.screen().root
    pid_atom = connection.intern_atom("_NET_WM_PID")
    delete = connection.intern_atom("WM_DELETE_WINDOW")
    proc = Path("/proc") / str(process.pid)
    binary = appdir / "usr/bin/yuelink"
    started = time.monotonic()
    selected = None
    first = None
    stats = {}
    while time.monotonic() - started < _START_SECONDS:
        if process.poll() is not None:
            raise RuntimeError(
                f"AppRun exited before close request with {process.returncode}"
            )
        for window in root.query_tree().children:
            if selected is not None and window.id != selected:
                continue
            try:
                if window.get_attributes().map_state != X.IsViewable:
                    continue
                pid = window.get_full_property(pid_atom, Xatom.CARDINAL)
                if not owned_window(
                    process.pid,
                    list(pid.value) if pid is not None else [],
                    window.get_wm_name(),
                    delete in window.get_wm_protocols(),
                ):
                    continue
                geometry = window.get_geometry()
                width, height = geometry.width, geometry.height
                if width < 900 or height < 600:
                    continue
                image = window.get_image(0, 0, width, height, X.ZPixmap, 0xFFFFFFFF)
            except error.BadWindow:
                continue
            stats = frame_stats(width, height, image.depth, image.data)
            if not populated(stats):
                continue
            paths = {
                row.split(maxsplit=_PROC_MAPS_PREFIX_FIELDS)[-1]
                for row in (proc / "maps").read_text().splitlines()
            }
            if (proc / "exe").readlink() != binary or not mapped(binary, paths):
                raise RuntimeError(
                    "window process does not map the packaged executable and libraries"
                )
            now = time.monotonic()
            print(
                json.dumps(
                    dict(
                        pid=process.pid,
                        window=window.id,
                        width=width,
                        height=height,
                        **stats,
                        rss_kib=int((proc / "statm").read_text().split()[1])
                        * os.sysconf("SC_PAGE_SIZE")
                        // 1024,
                        elapsed_ms=round(1000 * (now - started)),
                    )
                ),
                flush=True,
            )
            if first is None:
                selected = window.id
                first = now
                time.sleep(_FRAME_SECONDS)
                break
            if now - first < _FRAME_SECONDS:
                continue
            if process.poll() is not None:
                raise RuntimeError("process exited before WM_DELETE_WINDOW")
            window.send_event(
                event.ClientMessage(
                    window=window,
                    client_type=connection.intern_atom("WM_PROTOCOLS"),
                    data=(32, [delete, X.CurrentTime, 0, 0, 0]),
                )
            )
            connection.sync()
            code = process.wait(timeout=_LIMITS["DESKTOP_CLOSE_TIMEOUT_SECONDS"])
            visible = any(w.id == selected for w in root.query_tree().children)
            check_exit(code, visible, remaining(appdir, process.pid))
            print(
                f"WM_DELETE_WINDOW exit=0 remaining=0 close_ms={round(1000 * (time.monotonic() - now))}"
            )
            return
        time.sleep(_LIMITS["DESKTOP_WINDOW_POLL_SECONDS"])
    raise TimeoutError(
        f"no two attributable populated frames within {_START_SECONDS}s, last metrics={stats}"
    )


def main() -> int:
    # 只读模式仅检查解包后的文件，不启动 AppRun 或连接显示服务器。
    as_json = "--json" in sys.argv[1:]
    if as_json and sys.argv[1:] != ["--json"]:
        print(json.dumps({"ok": False, "error": "请仅使用 --json 参数"}, ensure_ascii=False))
        return 2
    try:
        root = os.environ.get("APPDIR")
        if not root:
            raise ValueError("未设置 APPDIR")
        appdir = Path(root).resolve(strict=True)
        launcher = appdir / "AppRun"
        binary = appdir / "usr/bin/yuelink"
        files = (launcher, *packaged_files(binary))
        for path in files:
            if not path.resolve().is_relative_to(appdir):
                raise ValueError(f"文件指向桌面包外部：{path.name}")
            if not path.is_file() or not path.stat().st_size:
                raise ValueError(f"桌面包文件缺失或为空：{path.name}")
            if path in (launcher, binary) and not os.access(path, os.X_OK):
                raise ValueError(f"桌面包文件不可执行：{path.name}")
    except (OSError, RuntimeError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "无法读取 APPDIR 下的桌面包"
        if as_json:
            print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return 1
    if as_json:
        report = {"ok": True, "stage": "桌面包文件", "checked": len(files)}
        print(json.dumps(report, ensure_ascii=False))
        return 0
    if platform.machine() != "x86_64" or os.geteuid() == 0:
        raise RuntimeError("expected a non-root amd64 guest")
    names = [
        line.split(":")[0].strip()
        for line in Path("/proc/net/dev").read_text().splitlines()[2:]
    ]
    if names != ["lo"]:
        raise RuntimeError("expected only the private loopback interface")
    with subprocess.Popen(
        [str(launcher)],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            measure(process, appdir)
        finally:
            if process.poll() is None:
                process.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
