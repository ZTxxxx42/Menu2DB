"""Menu2DB Windows 托盘启动器。

职责单一：不承载任何业务逻辑，只负责

1. 单实例（Windows named mutex），重复启动时打开已有界面；
2. 读取 ``data/ocr_settings.json`` 的 ``device``，选择 CPU / GPU 运行时；
3. 生成/更新 ``%LOCALAPPDATA%\\Menu2DB\\.env``（保留用户自定义项）；
4. 用内置运行时启动 ``python -m menu2db``，日志追加到 ``logs``；
5. 等待 127.0.0.1 就绪后打开浏览器，并在托盘提供退出入口。

构建方式见 ``scripts/build_windows.ps1``（PyInstaller --noconsole）。
仅依赖标准库 + pystray + Pillow。
"""

from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import locale
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

APP_NAME = "Menu2DB"
MUTEX_NAME = "Menu2DB.Launcher"
ERROR_ALREADY_EXISTS = 183
CREATE_NO_WINDOW = 0x08000000

# 默认端口避开常见开发服务（8000 常被占用），8765-8795 共 31 个候选。
DEFAULT_PORT = 8765
PORT_RANGE = range(8765, 8796)
LEGACY_PORTS = (8000,)
READY_TIMEOUT_SECONDS = 60.0
DEVICE_CHOICES = ("auto", "cpu", "gpu")
ENV_FILENAME = ".env"
RUNTIME_CPU = "cpu"
RUNTIME_GPU = "gpu"
SERVER_LOG_MAX_BYTES = 10 * 1024 * 1024
SERVER_LOG_BACKUPS = 3
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_DEV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

logger = logging.getLogger("menu2db.launcher")


class _JobBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]



# ---------------------------------------------------------------------------
# 路径与日志
# ---------------------------------------------------------------------------


def _install_dir() -> Path:
    """安装根目录：PyInstaller 下为 exe 所在目录，源码运行为仓库根。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


INSTALL_DIR = _install_dir()


def _local_appdata() -> Path:
    raw = os.environ.get("LOCALAPPDATA")
    if raw:
        return Path(raw)
    return Path.home() / "AppData" / "Local"


HOME_DIR = _local_appdata() / APP_NAME
DATA_DIR = HOME_DIR / "data"
LOG_DIR = HOME_DIR / "logs"
ENV_PATH = HOME_DIR / ".env"
LAUNCHER_LOG = LOG_DIR / "launcher.log"
SERVER_OUT_LOG = LOG_DIR / "server.out.log"
SERVER_ERR_LOG = LOG_DIR / "server.err.log"


def _read_text(path: Path) -> str:
    """读取文本：优先 UTF-8（含 BOM），失败时按系统 ANSI 代码页解码。

    用户可能用记事本以 ANSI/GBK 保存 .env 或 ocr_settings.json；直接
    ``read_text(encoding="utf-8")`` 会抛 UnicodeDecodeError 导致启动器静默退出。
    """
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        encoding = locale.getpreferredencoding(False) or "utf-8"
        logger.warning("文件不是 UTF-8，按 %s 解码：%s", encoding, path)
        return data.decode(encoding)


def _read_version(path: Path) -> str | None:
    """从 version.txt 提取 x.y.z 版本号；缺失或不可读时返回 None。"""
    try:
        text = _read_text(path)
    except (OSError, UnicodeError):
        return None
    match = re.search(r"\d+(?:\.\d+)+", text)
    return match.group(0) if match else None


def _setup_logging() -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            LAUNCHER_LOG, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
            root.addHandler(handler)
    except OSError:
        # 日志不可写时仍继续启动，错误会通过消息框/托盘提示。
        pass


def _show_message(title: str, text: str, *, error: bool = False) -> None:
    """无控制台时用系统消息框提示；非 Windows 仅记录日志。"""
    logger.error("%s: %s", title, text)
    if os.name != "nt":
        return
    try:
        flags = 0x10 if error else 0x40
        ctypes.windll.user32.MessageBoxW(None, text, title, flags | 0x40000)
    except Exception:
        logger.warning("显示消息框失败", exc_info=True)


# ---------------------------------------------------------------------------
# 单实例
# ---------------------------------------------------------------------------


def _acquire_mutex() -> Any | None:
    """返回持有的 mutex 句柄；已有实例时返回 None。非 Windows 不做限制。"""
    if os.name != "nt":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        raise OSError("CreateMutexW 失败")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return handle


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------


def _read_ocr_device(data_dir: Path) -> str:
    path = data_dir / "ocr_settings.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return "auto"
    except OSError:
        logger.warning("读取 %s 失败，按 auto 处理", path, exc_info=True)
        return "auto"
    needs_rewrite = False
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        encoding = locale.getpreferredencoding(False) or "utf-8"
        logger.warning("ocr_settings.json 不是 UTF-8，按 %s 解码：%s", encoding, path)
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            logger.warning("无法解码 %s，按 auto 处理", path)
            return "auto"
        needs_rewrite = True
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("解析 %s 失败，按 auto 处理", path)
        return "auto"
    if needs_rewrite:
        # 后端以 UTF-8 读取该文件；转写避免启动后因编码崩溃。
        try:
            temp = path.with_name(path.name + ".tmp")
            temp.write_text(text, encoding="utf-8")
            os.replace(temp, path)
            logger.info("已将 %s 转写为 UTF-8", path)
        except OSError:
            logger.warning("转写 %s 为 UTF-8 失败", path, exc_info=True)
    device = str(data.get("device") or "auto").strip().lower() if isinstance(data, dict) else "auto"
    if device not in DEVICE_CHOICES:
        logger.warning("ocr_settings.json 的 device=%r 无效，按 auto 处理", device)
        return "auto"
    return device


def _runtime_python(kind: str) -> Path:
    return INSTALL_DIR / f"runtime-{kind}" / "python" / "python.exe"


def _runtime_version(kind: str) -> str | None:
    return _read_version(INSTALL_DIR / f"runtime-{kind}" / "version.txt")


def _select_runtime(device: str) -> tuple[str, bool, str | None]:
    """返回 (runtime, gpu_available, notice)。

    偏好 GPU 但组件缺失、或 GPU 运行时与程序版本不一致时回退 CPU，
    notice 用于日志/托盘提示（同时会把生效 OCR_DEVICE 改为 cpu）。
    """
    app_version = _read_version(INSTALL_DIR / "version.txt")
    gpu_python = _runtime_python(RUNTIME_GPU)
    gpu_available = gpu_python.is_file()
    notice: str | None = None
    if device == "gpu":
        if not gpu_available:
            notice = "未安装 GPU 运行时，已使用 CPU；如需 GPU 请重新安装并勾选组件"
            logger.warning("%s（缺少 %s）", notice, gpu_python)
            return RUNTIME_CPU, False, notice
        gpu_version = _runtime_version(RUNTIME_GPU)
        if app_version and gpu_version and app_version != gpu_version:
            notice = (
                f"GPU 运行时版本 {gpu_version} 与程序 {app_version} 不一致，"
                "已使用 CPU；请重新安装并勾选 GPU 组件"
            )
            logger.warning(notice)
            return RUNTIME_CPU, True, notice
        return RUNTIME_GPU, True, None
    cpu_version = _runtime_version(RUNTIME_CPU)
    if app_version and cpu_version and app_version != cpu_version:
        logger.warning(
            "CPU 运行时版本 %s 与程序 %s 不一致，建议重新安装", cpu_version, app_version
        )
    return RUNTIME_CPU, gpu_available, None


def _read_env_values() -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = _read_text(ENV_PATH)
    except FileNotFoundError:
        return values
    except (OSError, UnicodeError):
        logger.warning("读取 %s 失败", ENV_PATH, exc_info=True)
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().upper()
        if not _DEV_KEY_RE.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _line_key(line: str) -> str | None:
    stripped = line.lstrip("﻿").strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    key = stripped.split("=", 1)[0].strip()
    if key.lower().startswith("export "):
        key = key[7:].lstrip()
    return key.upper()


def _upsert_env(updates: dict[str, str], preserve_existing: tuple[str, ...] = ()) -> None:
    """更新 .env 中指定键，其余行（注释、用户自定义项）原样保留。

    ``preserve_existing`` 中的键：文件里已有非空值时不覆盖。
    读取兼容 ANSI/GBK，写回始终为 UTF-8（无 BOM）。
    """
    try:
        original = _read_text(ENV_PATH).splitlines()
    except FileNotFoundError:
        original = []
    except (OSError, UnicodeError):
        logger.warning("读取 %s 失败，将重建", ENV_PATH, exc_info=True)
        original = []

    existing = _read_env_values()
    out: list[str] = []
    seen: set[str] = set()
    for line in original:
        key = _line_key(line)
        if key is None or key not in updates:
            out.append(line)
            continue
        if key in seen:
            continue
        seen.add(key)
        if key in preserve_existing and existing.get(key):
            out.append(line)
        else:
            out.append(f"{key}={updates[key]}")
    for key, value in updates.items():
        if key not in seen:
            out.append(f"{key}={value}")

    HOME_DIR.mkdir(parents=True, exist_ok=True)
    temp = ENV_PATH.with_name(ENV_PATH.name + ".tmp")
    temp.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
    os.replace(temp, ENV_PATH)


def _resolve_data_dir(raw: str) -> Path:
    """解析 DATA_DIR：相对路径按安装目录解析（与子进程 cwd 一致）。"""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = INSTALL_DIR / path
    return path.resolve()


def _managed_env(port: int, device: str, runtime: str, data_dir: Path) -> dict[str, str]:
    database_url = "sqlite:///" + (data_dir / "menu2db.db").as_posix()
    return {
        "DATA_DIR": str(data_dir),
        "DATABASE_URL": database_url,
        "OCR_CACHE_HOME": "C:/pdx_models",
        "APP_PORT": str(port),
        "OCR_DEVICE": device,
        "MENU2DB_RUNTIME": runtime,
    }


# ---------------------------------------------------------------------------
# 端口与实例探测
# ---------------------------------------------------------------------------


def _valid_port(value: object) -> int | None:
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _port_free(port: int) -> bool:
    if _valid_port(port) is None:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        try:
            sock.bind(("127.0.0.1", port))
        except (OSError, OverflowError, ValueError):
            return False
    return True


def _http_get(port: int, path: str, timeout: float = 1.0) -> str | None:
    """直连本机，显式绕过系统代理（避免健康检查被代理劫持）。"""
    if _valid_port(port) is None:
        return None
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            return None
        return response.read(8192).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def _is_menu2db(port: int) -> bool:
    body = _http_get(port, "/")
    return bool(body and "Menu2DB" in body)


def _candidate_ports(saved: str) -> list[int]:
    candidates: list[int] = []
    saved_port = _valid_port(saved)
    if saved_port is not None:
        candidates.append(saved_port)
    candidates.extend(port for port in PORT_RANGE if port not in candidates)
    candidates.extend(port for port in LEGACY_PORTS if port not in candidates)
    return candidates


def _find_running_instance(*, attempts: int = 1, delay: float = 0.0) -> int | None:
    saved = _read_env_values().get("APP_PORT", "")
    candidates = _candidate_ports(saved)
    for attempt in range(max(1, attempts)):
        for port in candidates:
            if _port_free(port):
                continue
            if _is_menu2db(port):
                return port
        if attempt + 1 < attempts:
            time.sleep(delay)
    return None


def _pid_listening_on(port: int) -> int | None:
    """通过 netstat 找到监听指定端口的 PID（仅用于结束无 mutex 的孤儿服务）。"""
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            encoding=locale.getpreferredencoding(False) or "utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    needle = f":{port}"
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP" or parts[3].upper() != "LISTENING":
            continue
        if not parts[1].endswith(needle):
            continue
        try:
            return int(parts[4])
        except ValueError:
            continue
    return None


def _terminate_orphan(port: int) -> bool:
    """结束未由启动器托管（无 mutex）的 Menu2DB 进程，返回端口是否释放。"""
    pid = _pid_listening_on(port)
    if pid is None:
        logger.warning("检测到端口 %s 上的 Menu2DB，但无法定位 PID", port)
        return False
    logger.warning("检测到未由启动器托管的 Menu2DB（端口 %s，pid %s），结束其进程树", port, pid)
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("结束孤儿服务失败", exc_info=True)
        return False
    for _ in range(10):
        if _port_free(port):
            return True
        time.sleep(0.5)
    return False


def _choose_port(override: int | None) -> int:
    if override is not None:
        port = _valid_port(override)
        if port is None:
            raise ValueError(f"端口无效：{override}")
        if not _port_free(port):
            raise RuntimeError(f"指定端口 {port} 已被占用")
        return port
    saved = _read_env_values().get("APP_PORT", "")
    for port in _candidate_ports(saved):
        if _port_free(port):
            return port
    raise RuntimeError(f"端口 {PORT_RANGE.start}-{PORT_RANGE.stop - 1} 均被占用")


def _wait_ready(proc: subprocess.Popen[bytes], port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        body = _http_get(port, "/api/health", timeout=1.0)
        if body is not None and '"status"' in body:
            return True
        time.sleep(0.5)
    return False


# ---------------------------------------------------------------------------
# 服务进程与 Job Object
# ---------------------------------------------------------------------------


def _create_job_object() -> tuple[Any | None, Any | None]:
    """创建 KILL_ON_JOB_CLOSE 的 Job，启动器退出/崩溃时自动结束子进程树。"""
    if os.name != "nt":
        return None, None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            logger.warning("CreateJobObjectW 失败")
            return None, None
        info = _JobExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            logger.warning("SetInformationJobObject 失败")
            kernel32.CloseHandle(job)
            return None, None
        return job, kernel32
    except (OSError, AttributeError):
        logger.warning("创建 Job Object 失败", exc_info=True)
        return None, None


def _assign_job(job: Any, kernel32: Any, proc: subprocess.Popen[bytes]) -> bool:
    handle = getattr(proc, "_handle", None)
    if not job or not kernel32 or not handle:
        return False
    try:
        if not kernel32.AssignProcessToJobObject(job, ctypes.c_void_p(handle)):
            logger.warning("AssignProcessToJobObject 失败（启动器退出时无法自动清理子进程）")
            return False
    except (OSError, AttributeError):
        logger.warning("分配 Job Object 失败", exc_info=True)
        return False
    return True


def _rotate_log(path: Path) -> None:
    try:
        if not path.is_file() or path.stat().st_size < SERVER_LOG_MAX_BYTES:
            return
        for index in range(SERVER_LOG_BACKUPS - 1, 0, -1):
            older = path.with_name(f"{path.name}.{index + 1}")
            if older.exists():
                older.unlink()
            current = path.with_name(f"{path.name}.{index}")
            if current.exists():
                os.replace(current, older)
        os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        logger.warning("轮转日志失败：%s", path, exc_info=True)


def _start_server(
    python: Path,
    port: int,
    runtime: str,
    env_values: dict[str, str],
    data_dir: Path,
) -> tuple[subprocess.Popen[bytes], Any, Any, Any, Any]:
    if not python.is_file():
        raise FileNotFoundError(f"找不到运行时解释器：{python}")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _rotate_log(SERVER_OUT_LOG)
    _rotate_log(SERVER_ERR_LOG)
    out_handle = open(SERVER_OUT_LOG, "ab", buffering=0)  # noqa: SIM115
    err_handle = open(SERVER_ERR_LOG, "ab", buffering=0)  # noqa: SIM115
    for handle, label in ((out_handle, "stdout"), (err_handle, "stderr")):
        handle.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start ({label}) =====\n".encode())

    env = os.environ.copy()
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    # .env 内容同样注入子进程环境：即使 cwd 不是数据目录，用户自定义项也会生效。
    env.update(env_values)
    # DATA_DIR / DATABASE_URL / OCR_CACHE_HOME 以 .env 中的现有值为准。
    managed = {
        "APP_PORT": str(port),
        "OCR_DEVICE": env_values.get("OCR_DEVICE", "auto"),
        "MENU2DB_RUNTIME": runtime,
    }
    env.update(managed)
    # 用启动器解析后的生效路径，保证读取 ocr_settings 与子进程使用同一目录。
    env["DATA_DIR"] = str(data_dir)
    env.setdefault("DATABASE_URL", "sqlite:///" + (data_dir / "menu2db.db").as_posix())
    env["MENU2DB_INSTALL_DIR"] = str(INSTALL_DIR)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # 运行时已清理 __pycache__，禁止运行期再生成缓存以保持安装体积。
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PATH"] = os.pathsep.join(
        [str(python.parent), str(python.parent / "Lib" / "site-packages"), env.get("PATH", "")]
    )

    job, kernel32 = _create_job_object()
    creationflags = CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            [str(python), "-m", "menu2db"],
            cwd=str(INSTALL_DIR),
            stdin=subprocess.DEVNULL,
            stdout=out_handle,
            stderr=err_handle,
            env=env,
            creationflags=creationflags,
        )
    except OSError:
        out_handle.close()
        err_handle.close()
        if job and kernel32:
            kernel32.CloseHandle(job)
        raise
    if job and kernel32:
        _assign_job(job, kernel32, proc)
    logger.info("已启动服务 pid=%s runtime=%s port=%s", proc.pid, runtime, port)
    return proc, job, kernel32, out_handle, err_handle


def _terminate_server(
    proc: subprocess.Popen[bytes] | None, job: Any = None, kernel32: Any = None
) -> None:
    if proc is not None and proc.poll() is None:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=CREATE_NO_WINDOW,
                    check=False,
                )
            else:
                proc.terminate()
            proc.wait(timeout=8)
        except (OSError, subprocess.SubprocessError):
            logger.warning("结束服务进程失败", exc_info=True)
            try:
                proc.kill()
            except OSError:
                pass
        logger.info("服务进程已结束 pid=%s", proc.pid)
    # 关闭 Job 会终止仍存活的 OCR 等子进程（KILL_ON_JOB_CLOSE）。
    if job and kernel32:
        try:
            kernel32.CloseHandle(job)
        except OSError:
            logger.warning("关闭 Job Object 失败", exc_info=True)


# ---------------------------------------------------------------------------
# 托盘
# ---------------------------------------------------------------------------


def _make_image() -> Any:
    from PIL import Image, ImageDraw, ImageFont

    size = 64
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, size - 2, size - 2), radius=14, fill=(28, 78, 156, 255))
    draw.rounded_rectangle((2, 2, size - 2, size - 2), radius=14, outline=(255, 255, 255, 60), width=2)
    try:
        font = ImageFont.load_default(size=30)
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    draw.text((size / 2, size / 2), "M2", fill=(255, 255, 255, 255), anchor="mm", font=font)
    return image


def _open_path(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            webbrowser.open(path.as_uri())
    except OSError:
        logger.warning("打开目录失败：%s", path, exc_info=True)


def _run_tray(
    port: int,
    proc: subprocess.Popen[bytes],
    *,
    data_dir: Path,
    notice: str | None,
    open_browser: bool,
    stop_event: threading.Event,
    failure: dict[str, str],
) -> None:
    import pystray

    url = f"http://127.0.0.1:{port}/"

    def open_ui(icon: Any, item: Any) -> None:
        webbrowser.open(url)

    def open_data(icon: Any, item: Any) -> None:
        _open_path(data_dir)

    def quit_app(icon: Any, item: Any) -> None:
        logger.info("用户从托盘退出")
        stop_event.set()
        icon.stop()

    def watch() -> None:
        ready = _wait_ready(proc, port, READY_TIMEOUT_SECONDS)
        if ready:
            logger.info("服务就绪：%s", url)
            if open_browser:
                webbrowser.open(url)
            if notice:
                logger.warning(notice)
                try:
                    icon.notify(notice, APP_NAME)
                except Exception:
                    logger.warning("托盘通知失败", exc_info=True)
            # 就绪后继续守护：服务异常退出时提示并关闭托盘。
            while not stop_event.is_set() and proc.poll() is None:
                time.sleep(1.0)
            if stop_event.is_set():
                return
            failure["reason"] = f"服务进程已退出（退出码 {proc.returncode}）"
        elif proc.poll() is not None:
            failure["reason"] = f"服务进程提前退出（退出码 {proc.returncode}）"
        else:
            failure["reason"] = f"等待服务超时（{READY_TIMEOUT_SECONDS:.0f}s）"
        logger.error(failure["reason"])
        try:
            icon.notify(f"{failure['reason']}，详见 {LAUNCHER_LOG}", APP_NAME)
        except Exception:
            logger.warning("托盘通知失败", exc_info=True)
        stop_event.set()
        icon.stop()

    icon = pystray.Icon(
        APP_NAME,
        _make_image(),
        f"{APP_NAME} - 127.0.0.1:{port}",
        menu=pystray.Menu(
            pystray.MenuItem("打开界面", open_ui, default=True),
            pystray.MenuItem("打开数据目录", open_data),
            pystray.MenuItem("退出", quit_app),
        ),
    )
    threading.Thread(target=watch, name="menu2db-readiness", daemon=True).start()
    icon.run()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_NAME, description="Menu2DB 托盘启动器")
    parser.add_argument("--port", type=int, default=None, help="覆盖监听端口（默认 8765-8795 自动选择）")
    parser.add_argument("--no-browser", action="store_true", help="调试：就绪后不打开浏览器")
    parser.add_argument("--no-tray", action="store_true", help="调试：不创建托盘，前台运行至进程退出")
    parser.add_argument(
        "--ignore-running",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser.parse_args(argv)


def run(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    mutex = _acquire_mutex()
    if mutex is None:
        # 未拿到 mutex：不再初始化日志，直接唤起已有实例。
        port = _find_running_instance(attempts=30, delay=0.5)
        if port is None:
            port = _valid_port(_read_env_values().get("APP_PORT", ""))
        if port is None:
            _show_message(APP_NAME, "Menu2DB 已在运行，但暂时无法连接界面，请稍后重试。", error=True)
            return 0
        if not args.no_browser:
            webbrowser.open(f"http://127.0.0.1:{port}/")
        return 0

    _setup_logging()
    logger.info("启动器启动：install=%s home=%s", INSTALL_DIR, HOME_DIR)

    try:
        if not args.ignore_running:
            orphan_port = _find_running_instance()
            if orphan_port is not None:
                # 有 Menu2DB 监听但没有启动器 mutex：视为孤儿，结束后重启。
                logger.warning("检测到无启动器托管的 Menu2DB（端口 %s）", orphan_port)
                _terminate_orphan(orphan_port)

        existing_env = _read_env_values()
        raw_data_dir = existing_env.get("DATA_DIR", "").strip()
        data_dir = _resolve_data_dir(raw_data_dir) if raw_data_dir else DATA_DIR
        device = _read_ocr_device(data_dir)
        runtime, _, notice = _select_runtime(device)
        # GPU 缺失或版本不一致而回退 CPU 时，生效设备同步为 cpu。
        effective_device = "cpu" if device == "gpu" and runtime == RUNTIME_CPU else device
        if notice:
            logger.warning(notice)

        data_dir.mkdir(parents=True, exist_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)

        port = _choose_port(args.port)
        updates = _managed_env(port, effective_device, runtime, data_dir)
        _upsert_env(
            updates,
            preserve_existing=("DATA_DIR", "DATABASE_URL", "OCR_CACHE_HOME"),
        )
        env_values = _read_env_values()
        logger.info(
            "配置：device=%s runtime=%s data_dir=%s port=%s cache=%s",
            effective_device,
            runtime,
            data_dir,
            port,
            env_values.get("OCR_CACHE_HOME", ""),
        )

        python = _runtime_python(runtime)
        proc, job, kernel32, out_handle, err_handle = _start_server(
            python, port, runtime, env_values, data_dir
        )
    except Exception as exc:
        logger.exception("启动失败")
        if not args.no_tray:
            _show_message(
                APP_NAME,
                f"Menu2DB 启动失败：{exc}\n\n日志：{LAUNCHER_LOG}\n服务输出：{SERVER_ERR_LOG}",
                error=True,
            )
        return 1

    stop_event = threading.Event()
    failure: dict[str, str] = {}
    url = f"http://127.0.0.1:{port}/"
    try:
        if args.no_tray:
            logger.info("--no-tray：前台运行，服务端口 %s", port)
            ready = _wait_ready(proc, port, READY_TIMEOUT_SECONDS)
            if not ready:
                failure["reason"] = "等待服务超时或服务进程提前退出"
                logger.error(failure["reason"])
            else:
                if not args.no_browser:
                    webbrowser.open(url)
                while proc.poll() is None and not stop_event.is_set():
                    time.sleep(0.5)
        else:
            _run_tray(
                port,
                proc,
                data_dir=data_dir,
                notice=notice,
                open_browser=not args.no_browser,
                stop_event=stop_event,
                failure=failure,
            )
    except KeyboardInterrupt:
        logger.info("收到中断信号")
    except Exception as exc:
        logger.exception("托盘运行失败")
        failure["reason"] = f"托盘运行失败：{exc}"
    finally:
        _terminate_server(proc, job, kernel32)
        out_handle.close()
        err_handle.close()

    if failure.get("reason") and not args.no_tray:
        _show_message(
            APP_NAME,
            f"{failure['reason']}。\n\n日志：{LAUNCHER_LOG}\n服务输出：{SERVER_ERR_LOG}",
            error=True,
        )
    return 0 if not failure.get("reason") else 1


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
