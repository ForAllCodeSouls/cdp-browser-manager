"""本地进程运行时：不用 Docker，manager 直接在本机拉起 Chrome 进程。

用途：二进制部署 / 无 Docker 或无法访问外网、无法拉取镜像的服务器。

核心设计（关键的“零侵入适配”）：
  manager 全项目都通过 `container_ip_by_id(container_id)` 拿到一个 IP，再访问
  `http://<ip>:9222/...`。Docker 模式下这个 IP 是容器内网 IP。本地模式下：
    - 每个实例分配一个独立回环 IP：127.0.0.<n>（n 从 2 起）；
    - Chrome 真实监听 127.0.0.1:<real_debug_port>（Chrome 136+ 强制绑回环，
      --remote-debugging-address 被忽略，无法直接绑到 127.0.0.<n>）；
    - 本模块为每个实例起一个纯 Python TCP 转发器，监听 <loop_ip>:9222，
      转发到 127.0.0.1:<real_debug_port>。
  于是 `container_ip_by_id` 只要在本地模式返回该实例的回环 IP，全部 11 处 CDP
  访问点（HTTP/WS/抓屏/DevTools/noVNC）无需任何改动即可工作；Docker 路径零改动。

同样地，full 模式的 VNC(5900)/noVNC(6080) 也用回环 IP + 转发器暴露，
这样 to_view 生成的同源代理地址、VNC 代理路由都能原样复用。

进程模型：
  - 每个实例一个“进程组”：Chrome(+Xvfb+x11vnc+websockify)，用 subprocess.Popen
    start_new_session=True 起独立会话，停止时 kill 整个进程组，杜绝孤儿进程。
  - 所有本地实例元数据写进 <DATA_DIR>/local_instances.json，manager 重启后
    restore_local_instances() 读回并用 pid 存活探测判定 running / exited。
  - 转发器是 daemon 线程，跟随 manager 进程退出；实例停止时主动关闭监听 socket。

平台：面向 Linux 服务器（127.0.0.0/8 整段默认都绑在回环）。macOS/Windows 上
127.0.0.x 通常也可用；若某平台不支持绑定非 127.0.0.1 的回环地址，可用环境变量
LOCAL_LOOPBACK_BASE 改成其它本机地址段（如 127.0.1.0），需系统预先配置该段路由。
"""

import os
import sys
import json
import re
import time
import socket
import threading
import subprocess
import shutil
from pathlib import Path

from fastapi import Request

# 依赖经 bind_core_deps 注入；测试对 main.X 的 patch 仍然生效。
if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

REQUIRED_DEPS = (
    "log", "DATA_DIR", "_load_json", "_save_json", "_STORE_LOCK",
    "INSTANCES", "LOCK", "STORE_FILES",
    "PORT_DEBUG_START", "PORT_DEBUG_END",
    "PORT_VNC_START", "PORT_VNC_END", "PORT_NOVNC_START", "PORT_NOVNC_END",
    "find_free", "collect_used_ports", "normalize_browser_launcher",
    "normalize_timezone", "normalize_vnc_refresh",
    "get_global_vnc_refresh", "BROWSER_PORTS_BIND",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


def _sibling(name):
    """导入兄弟模块，兼容包内/顶层两种形态。

    chrome_stealth.py 只在仓库根（无 app/ 副本），browser_fetch.py 两处都有。
    因此先试包内相对导入，失败再退回顶层模块——两种部署形态根目录均在 sys.path。
    """
    import importlib
    if __package__:
        try:
            return importlib.import_module(f".{name}", package=__package__)
        except ModuleNotFoundError:
            pass
    return importlib.import_module(name)


# =====================================================================
# 配置与文件约定
# =====================================================================
RUNTIME_BACKEND = (os.environ.get("RUNTIME_BACKEND", "docker").strip().lower() or "docker")
if RUNTIME_BACKEND not in ("docker", "local"):
    RUNTIME_BACKEND = "docker"

# 本地内核安装根目录：先读环境变量，否则 <DATA_DIR>/browsers（与 browser_fetch.py 默认一致）
def browser_root():
    m = _m()
    env = os.environ.get("LOCAL_BROWSER_DIR", "").strip()
    if env:
        return Path(env)
    return Path(m.DATA_DIR) / "browsers"


# 本地实例元数据持久化文件（与 main 共享 DATA_DIR）
def state_file():
    return Path(_m().DATA_DIR) / "local_instances.json"


# 进程日志目录
def log_dir():
    return Path(_m().DATA_DIR) / "local_logs"


# 回环 IP 分配基数：127.0.0.<n>，可整体改段（如 127.0.1.<n> 需系统配路由）
LOOPBACK_PREFIX = os.environ.get("LOCAL_LOOPBACK_BASE", "127.0.0").strip() or "127.0.0"
LOOPBACK_START = int(os.environ.get("LOCAL_LOOPBACK_START", "2"))
LOOPBACK_END = 254

# 本地实例运行态（不持久化，manager 重启即失效）：sid -> {
#   "ip", "real_debug_port", "procs":[Popen], "forwarders":[Forwarder], "profile_dir" }
_RUNTIME = {}
_RUNTIME_LOCK = threading.Lock()
# 启动中对 IP/端口的临时预留，避免并发启动选到同一资源（成功落盘或异常后释放）
_PENDING_IPS = set()
_PENDING_PORTS = set()


def is_local():
    """当前是否本地进程模式。"""
    return RUNTIME_BACKEND == "local"


# =====================================================================
# TCP 转发器：<listen_ip>:<listen_port> -> 127.0.0.1:<target_port>
# =====================================================================
class Forwarder:
    """纯 Python TCP 转发器；每个连接一对线程做双向拷贝。守护线程，随进程退出。"""

    def __init__(self, listen_ip, listen_port, target_port, log=None):
        self.listen_ip = listen_ip
        self.listen_port = listen_port
        self.target_port = target_port
        self.log = log
        self._sock = None
        self._running = False
        self._thread = None

    def start(self, timeout=10.0):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self.listen_ip, self.listen_port))
        s.listen(128)
        s.settimeout(0.5)
        self._sock = s
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name=f"fwd-{self.listen_ip}:{self.listen_port}")
        self._thread.start()
        return self

    def _loop(self):
        while self._running:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._pipe, args=(conn,), daemon=True).start()

    def _pipe(self, conn):
        upstream = None
        try:
            upstream = socket.create_connection(("127.0.0.1", self.target_port), timeout=5)
            upstream.settimeout(None)
            conn.settimeout(None)

            def copy(src, dst):
                try:
                    while True:
                        data = src.recv(65536)
                        if not data:
                            break
                        dst.sendall(data)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t = threading.Thread(target=copy, args=(upstream, conn), daemon=True)
            t.start()
            copy(conn, upstream)
            t.join(timeout=5)
        except OSError as e:
            if self.log:
                self.log.debug("转发器 %s:%s 连接失败: %s", self.listen_ip, self.listen_port, e)
        finally:
            for s in (conn, upstream):
                try:
                    if s:
                        s.close()
                except OSError:
                    pass

    def stop(self):
        self._running = False
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass


# =====================================================================
# 内核可执行文件解析
# =====================================================================
def _exe_rel(mode):
    return {
        "full": "chrome-linux64/chrome",
        "headless": "chrome-headless-shell-linux64/chrome-headless-shell",
    }.get(mode)


def version_sort_key(name):
    """点分数字版本排序键：按段数值比较，避免字典序把 99 排在 100 之后。

    非数字段（如自定义版本标签）回退为字符串，保证混合命名也可稳定排序。
    """
    parts = str(name).split(".")
    return tuple((1, int(p)) if p.isdigit() else (0, p) for p in parts)


def resolve_browser_exe(mode, version=""):
    """按 browser_fetch.py 的目录约定找可执行文件，找不到返回空串。

    查找顺序：显式 version -> LOCAL_CHROME_VERSION -> 该 mode 下最新安装版本。
    full 与 headless-new 共用完整 chrome（headless-new 只是加 --headless=new）。
    """
    if mode not in ("full", "headless", "headless-new"):
        return "", ""
    actual_mode = "full" if mode == "headless-new" else mode
    rel = _exe_rel(actual_mode)
    if not rel:
        return "", ""
    root = browser_root() / actual_mode
    candidates = []
    ver = version or os.environ.get("LOCAL_CHROME_VERSION", "").strip()
    if ver:
        candidates.append(root / ver)
    if root.is_dir():
        # 版本目录按数值化版本倒序（最新优先）；字典序会在 9/10、99/100 处选错。
        for d in sorted(root.iterdir(), key=lambda p: version_sort_key(p.name), reverse=True):
            if d.is_dir() and d not in candidates:
                candidates.append(d)
    for d in candidates:
        exe = d / rel
        if exe.is_file():
            return str(exe.resolve()), d.name
    return "", ""


# =====================================================================
# 持久化状态
# =====================================================================
def _load_state():
    m = _m()
    try:
        data = m._load_json(state_file(), {})
        return data if isinstance(data, dict) else {}
    except Exception as e:
        m.log.debug("读取本地实例状态失败: %s", e)
        return {}


def _save_state(state):
    m = _m()
    with m._STORE_LOCK:
        m._save_json(state_file(), state)


# =====================================================================
# 进程存活探测
# =====================================================================
def pid_alive(pid):
    if not pid or not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _kill_process_group(proc):
    """终止整个进程组并限时回收，避免僵尸进程与忽略 SIGTERM 的残留。"""
    import signal
    from subprocess import TimeoutExpired

    try:
        pgid = os.getpgid(proc.pid)
        if pgid == os.getpgrp():
            raise OSError("refusing to signal current process group")
        os.killpg(pgid, signal.SIGTERM)
        deadline = time.monotonic() + 2.0
        while True:
            try:
                proc.poll()
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                try:
                    os.killpg(pgid, getattr(signal, "SIGKILL", signal.SIGTERM))
                except ProcessLookupError:
                    pass
                break
            time.sleep(min(0.05, remaining))
        try:
            proc.wait(timeout=1.0)
        except TimeoutExpired:
            pass
    except (OSError, AttributeError):
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, TimeoutExpired):
                pass
        except Exception:
            pass


# =====================================================================
# 启动本地实例
# =====================================================================
def _pick_loopback_ip(state):
    used = {v.get("ip") for v in state.values()} if isinstance(state, dict) else set()
    # 运行态已占用的也要避开
    with _RUNTIME_LOCK:
        used |= {r.get("ip") for r in _RUNTIME.values()}
    for n in range(LOOPBACK_START, LOOPBACK_END + 1):
        ip = f"{LOOPBACK_PREFIX}.{n}"
        if ip not in used:
            return ip
    raise RuntimeError("回环 IP 池耗尽")


def _pick_internal_port():
    """Chrome 真实监听端口：直接用 debug 池之外的段，避免与对外 debug_port 冲突。"""
    # 用 40000 段做内部端口，避免与容器端口池交集；转发器对外仍暴露 debug_port:9222 约定。
    m = _m()
    used = set()
    for r in _RUNTIME.values():
        if r.get("real_debug_port"):
            used.add(r["real_debug_port"])
    for p in range(40000, 40500):
        if p not in used and _port_free(p):
            return p
    raise RuntimeError("内部调试端口池耗尽")


def _port_free(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _build_chrome_args(mode, profile_dir, real_port, proxy, stealth, timezone):
    args = [
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={real_port}",
        "--remote-debugging-address=127.0.0.1",
        "--remote-allow-origins=*",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--disable-search-engine-choice-screen",
        "--disable-default-apps",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-domain-reliability",
        "--metrics-recording-only",
        "--test-type=gpu",
        "--disable-infobars",
        "--disable-features=Translate,OptimizationHints,MediaRouter",
        "--window-size=1920,1080",
    ]
    if stealth:
        args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    if proxy:
        args.append(f"--proxy-server={proxy}")
    if mode == "headless-new":
        args.append("--headless=new")
    if mode == "headless":
        args.append("--headless")
    return args


def find_browser_exe(mode, log=None):
    """按版本化目录约定查找可执行文件：取该 mode 下最新版本。找不到返回空串。

    full / headless-new 共用完整 chrome；headless 用 chrome-headless-shell。
    """
    actual_mode = "full" if mode == "headless-new" else mode
    exe, _ver = resolve_browser_exe(actual_mode)
    return exe


def _prepare_profile(profile_mode, profile_name, sid):
    """返回 (profile_dir, is_temp)。持久目录放 <DATA_DIR>/local_profiles/<name>。"""
    m = _m()
    if profile_mode == "persistent":
        name = (profile_name or "").strip() or sid[:12]
        base = Path(m.DATA_DIR) / "local_profiles"
        base.mkdir(parents=True, exist_ok=True)
        d = base / re_safe(name)
        d.mkdir(parents=True, exist_ok=True)
        return str(d.resolve()), False
    tmp = Path(tempfile.mkdtemp(prefix="cdp-profile-"))
    return str(tmp.resolve()), True


def re_safe(name):
    import re
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "-", str(name)).strip("-.")[:64]
    return safe or "profile"


def start_local_instance(sid, *, profile_mode="ephemeral", profile_name="",
                         browser_mode="full", proxy="", browser_launcher="chrome",
                         browser_stealth=False, timezone="", vnc_refresh=""):
    """启动一个本地 Chrome 实例，返回与 Docker 版 info 同结构的 dict。

    分配：独立回环 IP、对外 debug_port（+ VNC/noVNC）、真实调试端口；
    起 Chrome 进程组 + 转发器；写元数据；返回 info。失败时清理已起资源并抛异常。
    """
    import re
    import tempfile
    m = _m()
    log = m.log
    browser_mode = browser_mode if browser_mode in ("full", "headless", "headless-new") else "full"
    launcher = m.normalize_browser_launcher(browser_launcher)
    if launcher == "pydoll":
        # 本地模式没有容器内 Python + pydoll，退化为 chrome（行为等价：同二进制）。
        log.info("本地模式不支持 pydoll 启动器，已用 chrome 直接启动")
        launcher = "chrome"
    stealth = bool(browser_stealth)
    timezone = m.normalize_timezone(timezone)
    proxy = str(proxy or "").strip()
    if proxy and not re.match(r"^(http|https|socks5|socks4)://[^\s'\"]+$", proxy):
        raise ValueError("代理地址格式不合法（仅支持 http/https/socks5/socks4）")
    vnc_key = m.normalize_vnc_refresh(vnc_refresh or m.get_global_vnc_refresh())

    exe = find_browser_exe(browser_mode, log)
    if not exe or not Path(exe).is_file():
        raise RuntimeError(
            "本地模式找不到浏览器内核（%s）。请先用 browser_fetch.py 下载或导入，"
            "或设置 LOCAL_BROWSER_DIR 指向已装内核目录。" % browser_mode
        )

    state = _load_state()
    # 分配回环 IP（避开已被本地实例占用与其他并发启动预留的）。
    with _RUNTIME_LOCK:
        used_ips = {v.get("local_ip") for v in state.values()} | set(_PENDING_IPS)
    loop_ip = ""
    for n in range(LOOPBACK_START, LOOPBACK_END + 1):
        candidate = f"{LOOPBACK_PREFIX}.{n}"
        if candidate not in used_ips and _ip_available(candidate):
            loop_ip = candidate
            break
    if not loop_ip:
        raise RuntimeError("本地回环 IP 池耗尽（%s.%d-%d）" % (LOOPBACK_PREFIX, LOOPBACK_START, LOOPBACK_END))

    with m.LOCK, _RUNTIME_LOCK:
        used = m.collect_used_ports()
        for p in _PENDING_PORTS:
            used["debug"].add(p)
            used["vnc"].add(p)
            used["novnc"].add(p)
        # 把本地实例已占用的端口也加入避让（collect_used_ports 只看 Docker 容器）。
        for v in state.values():
            for k in ("debug_port", "vnc_port", "novnc_port"):
                p = v.get(k)
                if p and k == "debug_port" and m.PORT_DEBUG_START <= p <= m.PORT_DEBUG_END:
                    used["debug"].add(p)
                elif p and k == "vnc_port" and m.PORT_VNC_START <= p <= m.PORT_VNC_END:
                    used["vnc"].add(p)
                elif p and k == "novnc_port" and m.PORT_NOVNC_START <= p <= m.PORT_NOVNC_END:
                    used["novnc"].add(p)
        debug_port = m.find_free(m.PORT_DEBUG_START, m.PORT_DEBUG_END, used["debug"])
        if browser_mode in ("headless", "headless-new"):
            vnc_port = novnc_port = None
        else:
            vnc_port = m.find_free(m.PORT_VNC_START, m.PORT_VNC_END, used["vnc"])
            novnc_port = m.find_free(m.PORT_NOVNC_START, m.PORT_NOVNC_END, used["novnc"])
        real_debug_port = _pick_internal_port()

    # 日志目录先于临时 profile 创建，避免 profile 已建而日志目录失败时残留。
    ldir = log_dir()
    ldir.mkdir(parents=True, exist_ok=True)
    log_path = str(ldir / f"{sid[:12]}.log")
    profile_dir, is_temp = _prepare_profile(profile_mode, profile_name, sid)

    procs = []
    forwarders = []
    reserved = False
    reserved_ports = [p for p in (debug_port, vnc_port, novnc_port, real_debug_port) if p]
    try:
        with _RUNTIME_LOCK:
            _PENDING_IPS.add(loop_ip)
            _PENDING_PORTS.update(reserved_ports)
        reserved = True
        # 伪装偏好写入（chrome 路径）：复用 chrome_stealth.apply()。
        if stealth:
            try:
                stealth_apply = _sibling("chrome_stealth").apply
                stealth_apply(profile_dir)
            except Exception as e:
                log.warning("本地实例伪装偏好写入跳过: %s", e)

        env = os.environ.copy()
        if timezone:
            tzpath = Path("/usr/share/zoneinfo") / timezone
            if tzpath.exists():
                env["TZ"] = timezone
            else:
                log.warning("本地实例时区 %s 无 zoneinfo，回落系统默认", timezone)
        # full 模式需要 DISPLAY：有 Xvfb 就起一个，否则明确报错提示用 headless-new。
        if browser_mode == "full" and shutil.which("Xvfb"):
            display_num = 100 + (int(loop_ip.rsplit(".", 1)[1]) % 100)
            env["DISPLAY"] = f":{display_num}"
            xvfb = subprocess.Popen(
                ["Xvfb", env["DISPLAY"], "-screen", "0", "1920x1080x24", "-nolisten", "tcp"],
                stdout=open(log_path, "a"), stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            procs.append(xvfb)
        elif browser_mode == "full" and not os.environ.get("DISPLAY"):
            raise RuntimeError(
                "full 模式需要 X 显示：本机未安装 Xvfb 且未设 DISPLAY。请改用 headless-new "
                "内核，或安装 xvfb（apt install -y xvfb）。"
            )

        args = _build_chrome_args(browser_mode, profile_dir, real_debug_port,
                                  proxy, stealth, timezone)
        lf = open(log_path, "a")
        chrome = subprocess.Popen(
            [exe] + args + ["about:blank"],
            stdout=lf, stderr=subprocess.STDOUT,
            start_new_session=True, env=env,
        )
        procs.append(chrome)

        # 转发器：<loop_ip>:9222 -> 127.0.0.1:<real_debug_port>
        fwd = Forwarder(loop_ip, 9222, real_debug_port, log)
        fwd.start()
        forwarders.append(fwd)
        # full 模式 VNC/noVNC 转发（若本机启动了相应服务则转发，否则仅 CDP 可用）
        if browser_mode == "full":
            for listen_p, target_p in ((5900, 5900), (6080, 6080)):
                try:
                    fw = Forwarder(loop_ip, listen_p, target_p, log)
                    fw.start()
                    forwarders.append(fw)
                except OSError as e:
                    log.debug("VNC 端口 %s 转发未起（不影响 CDP 抓屏）: %s", listen_p, e)

        info = {
            "sid": sid,
            "container_id": "",  # 本地模式无容器；container_ip_by_id 按 sid 查本地 ip
            "local_ip": loop_ip,
            "local": True,
            "created_at": time.time(),
            "debug_port": debug_port,
            "vnc_port": vnc_port,
            "novnc_port": novnc_port,
            "status": "running",
            "cdp_ready": False,
            "browser_mode": browser_mode,
            "browser_launcher": launcher,
            "browser_stealth": stealth,
            "profile_mode": profile_mode,
            "profile_name": profile_name if profile_mode == "persistent" else "",
            "vnc_refresh": vnc_key,
            "timezone": timezone,
            "pid": chrome.pid,
            "real_debug_port": real_debug_port,
            "log_file": log_path,
        }
        # 持久化（PID 用于重启后存活判定；procs/forwarders 不入盘）
        state[sid] = dict(info)
        _save_state(state)
        with _RUNTIME_LOCK:
            _RUNTIME[sid] = {
                "ip": loop_ip, "real_debug_port": real_debug_port,
                "procs": procs, "forwarders": forwarders,
                "profile_dir": profile_dir, "is_temp": is_temp,
            }
        log.info("本地实例启动 %s：内核=%s exe=%s ip=%s CDP=%s->%s profile=%s",
                 sid[:8], browser_mode, exe, loop_ip, 9222, real_debug_port, profile_dir)
        return info
    except Exception:
        for fw in forwarders:
            fw.stop()
        for p in procs:
            _kill_process_group(p)
        # 临时目录清理
        try:
            if is_temp and Path(profile_dir).exists():
                shutil.rmtree(profile_dir, ignore_errors=True)
        except Exception:
            pass
        raise
    finally:
        if reserved:
            with _RUNTIME_LOCK:
                _PENDING_IPS.discard(loop_ip)
                for p in reserved_ports:
                    _PENDING_PORTS.discard(p)


def _ip_available(ip):
    """测试该回环 IP 能否绑定 9222（探测端口可用性，非强绑定）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((ip, 0))
        return True
    except OSError:
        return False
    finally:
        s.close()


# =====================================================================
# 停止 / 状态 / 恢复
# =====================================================================
def stop_local_instance(sid):
    """停止本地实例及其进程组 / 转发器；清理临时 profile。返回是否成功。"""
    m = _m()
    log = m.log
    with _RUNTIME_LOCK:
        state = _load_state()
        info = state.get(sid)
        rt = _RUNTIME.pop(sid, None)
    if rt:
        for fw in rt.get("forwarders", []):
            fw.stop()
        for p in rt.get("procs", []):
            _kill_process_group(p)
        if rt.get("is_temp") and rt.get("profile_dir"):
            shutil.rmtree(rt["profile_dir"], ignore_errors=True)
    elif info and info.get("pid"):
        # manager 重启后的运行态丢失：核验进程命令行确属本实例再兜底 kill，
        # 避免 PID 复用误杀无关进程。
        pid = info.get("pid")
        port = info.get("real_debug_port")
        if type(pid) is int and pid > 1 and port:
            try:
                with open("/proc/%d/cmdline" % pid, "rb") as f:
                    args = f.read().rstrip(b"\0").split(b"\0")
                if ("--remote-debugging-port=%s" % port).encode() in args:
                    os.kill(pid, 15)
            except OSError:
                pass
    with _RUNTIME_LOCK:
        state = _load_state()
        state.pop(sid, None)
        _save_state(state)
    log.info("本地实例停止 %s", sid[:8])
    return True


def sync_local_instances():
    """刷新本地实例状态：pid 存活=running，否则 exited；写回 main.INSTANCES。"""
    m = _m()
    state = _load_state()
    with m.LOCK:
        items = list(m.INSTANCES.items())
    for sid, item in items:
        if not item.get("local"):
            continue
        rec = state.get(sid) or item
        alive = pid_alive(rec.get("pid")) and _cdp_responds(item.get("local_ip") or rec.get("local_ip"))
        new_status = "running" if alive else "exited"
        with m.LOCK:
            cur = m.INSTANCES.get(sid)
            if cur is None:
                continue
            cur["status"] = new_status
            if not alive:
                cur["cdp_ready"] = False


def _cdp_responds(ip, timeout=1):
    if not ip:
        return False
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{ip}:9222/json/version", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def restore_local_instances():
    """manager 启动时读回本地实例元数据，按 pid 存活判定是否恢复进 INSTANCES。"""
    m = _m()
    state = _load_state()
    restored = 0
    with m.LOCK:
        for sid, rec in state.items():
            if sid in m.INSTANCES:
                continue
            alive = pid_alive(rec.get("pid"))
            info = dict(rec)
            info["local"] = True
            info["status"] = "running" if alive else "exited"
            info["cdp_ready"] = False
            m.INSTANCES[sid] = info
            if alive:
                restored += 1
    # 重建转发器：manager 重启后原转发线程没了，但 Chrome 还在。给存活实例重挂转发器。
    for sid, rec in state.items():
        if pid_alive(rec.get("pid")) and rec.get("local_ip"):
            _ensure_forwarder(sid, rec)
    return restored


def _ensure_forwarder(sid, rec):
    with _RUNTIME_LOCK:
        if sid in _RUNTIME:
            return
        ip = rec.get("local_ip")
        rp = rec.get("real_debug_port")
        if not ip or not rp:
            return
        fwd = None
        try:
            fwd = Forwarder(ip, 9222, rp, _m().log).start()
            _RUNTIME[sid] = {
                "ip": ip, "real_debug_port": rp,
                "procs": [], "forwarders": [fwd],
                "profile_dir": "", "is_temp": False,
            }
        except OSError as e:
            _m().log.debug("本地实例 %s 重建转发器失败: %s", sid[:8], e)


def local_container_ip(container_id, sid=""):
    """本地模式下由 sid 取回环 IP；供 main.container_ip_by_id 分派调用。"""
    with _RUNTIME_LOCK:
        rt = _RUNTIME.get(sid)
        if rt and rt.get("ip"):
            return rt["ip"]
    state = _load_state()
    rec = state.get(sid)
    if rec and rec.get("local_ip"):
        return rec["local_ip"]
    return ""


def local_logs(sid, tail=120):
    """读取本地实例进程日志（替代 Docker container_logs）。"""
    state = _load_state()
    rec = state.get(sid) or {}
    path = rec.get("log_file") or str(log_dir() / f"{sid[:12]}.log")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-tail:])
    except FileNotFoundError:
        return ""
    except Exception as e:
        return f"[读取本地日志失败: {e}]"


def cleanup_all_local():
    """进程退出时的兜底清理（由 main atexit 调用，best-effort）。"""
    with _RUNTIME_LOCK:
        items = list(_RUNTIME.items())
    for sid, rt in items:
        for fw in rt.get("forwarders", []):
            fw.stop()
        for p in rt.get("procs", []):
            try:
                if p.poll() is None:
                    _kill_process_group(p)
            except Exception:
                pass


# =====================================================================
# 管理 API（由 main.register 接入）
# =====================================================================
async def api_runtime_status():
    from fastapi.responses import JSONResponse
    root = str(browser_root())
    cores = []
    for mode in ("full", "headless"):
        exe, ver = resolve_browser_exe(mode)
        cores.append({"mode": mode, "version": ver, "exe": exe, "ok": bool(exe)})
    return JSONResponse({
        "backend": RUNTIME_BACKEND,
        "browser_root": root,
        "cores": cores,
        "local_instances": len(_load_state()),
        "platform_ok": True,
    })


async def api_browser_install(request: Request):
    """触发内核下载/导入。body: {action: download|import, mode, version, url, sha256, zip_path}。"""
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    _bf = _sibling("browser_fetch")
    fetch_cftt_meta, select_download, download_zip = (
        _bf.fetch_cftt_meta, _bf.select_download, _bf.download_zip)
    install_zip, sha256_file, CFTT_VERSIONS = (
        _bf.install_zip, _bf.sha256_file, _bf.CFTT_VERSIONS)
    from starlette.concurrency import run_in_threadpool
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求体必须是 JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体必须是 JSON 对象")
    action = str(body.get("action") or "").lower()
    mode = str(body.get("mode") or "full")
    if mode not in ("full", "headless"):
        raise HTTPException(400, "mode 必须是 full 或 headless")
    out = str(browser_root())
    try:
        if action == "download":
            def work():
                url = str(body.get("url") or "")
                version = str(body.get("version") or "")
                sha = str(body.get("sha256") or "")
                platform = str(body.get("platform") or "")
                if url:
                    if not url.startswith("https://"):
                        raise ValueError("下载地址必须是 https://")
                    version = version or "custom"
                else:
                    pf = _sibling("browser_fetch").detect_platform(platform)
                    meta = fetch_cftt_meta()
                    if version:
                        meta = fetch_cftt_meta(CFTT_VERSIONS)
                    version, url = select_download(meta, mode, pf)
                plat = str(body.get("platform") or "auto")
                for name, value in (("version", version), ("platform", plat)):
                    if not re.fullmatch(r"[A-Za-z0-9._-]+", value) or ".." in value:
                        raise ValueError("%s 含非法字符" % name)
                cache = Path(out) / ".cache"
                cache.mkdir(parents=True, exist_ok=True)
                zpath = cache / f"{mode}-{version}-{plat}.zip"
                download_zip(url, str(zpath))
                if sha and sha256_file(zpath) != sha.lower():
                    raise ValueError("SHA256 校验失败")
                res = install_zip(zpath, mode, out, version, sha)
                try:
                    zpath.unlink(missing_ok=True)
                except Exception:
                    pass
                return res
            res = await run_in_threadpool(work)
            return JSONResponse({"ok": True, "result": res})
        if action == "import":
            zpath = str(body.get("zip_path") or "")
            version = str(body.get("version") or "")
            sha = str(body.get("sha256") or "")
            if not zpath or not Path(zpath).is_file():
                raise HTTPException(400, "zip_path 指向的文件不存在")
            if not version:
                raise HTTPException(400, "导入必须提供 version")
            res = await run_in_threadpool(
                install_zip, zpath, mode, out, version, sha,
                str(body.get("platform") or "linux64"))
            return JSONResponse({"ok": True, "result": res})
        raise HTTPException(400, "action 必须是 download 或 import")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"内核安装失败: {e}")


def register(app):
    """注册本地运行时管理路由。"""
    app.add_api_route("/api/runtime/status", api_runtime_status, methods=["GET"])
    app.add_api_route("/api/runtime/browser/install", api_browser_install, methods=["POST"])
