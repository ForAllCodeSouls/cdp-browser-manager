#!/usr/bin/env python3
"""容器内可选的 pydoll 启动器（BROWSER_LAUNCHER=pydoll 时由 start.sh 调用）。

为什么要有这个文件
------------------
start.sh 默认直接启动 chrome 二进制。这个脚本是**可选**的第二条启动路径：用 pydoll
（Python CDP 库）把同一个 chrome 拉起来。CDP 端口、命令行参数、协议完全一致，
外部程序连接方式不变——换的只是「谁把浏览器进程启动起来」。

基于 pydoll 3.0.1 源码核实的行为（决定了下面的写法）
--------------------------------------------------
- 启动路径不加 --enable-automation，就绪探测只发 Browser.getVersion（浏览器级命令），
  不会触发 Runtime.enable / Runtime.evaluate，启动阶段天然低暴露。
- 调试端口由 ``connection_port`` 决定，内部拼 --remote-debugging-port={port}；
  且 pydoll 会强制补上 --no-first-run / --no-default-browser-check。参数重复时
  ``add_argument`` 直接抛 ArgumentAlreadyExistsInOptions（发生在 Chrome() 构造期，
  不是可以逐条 try 的循环里），所以参数清单必须先剔除这三类，行为与直接启动一致。
- 二进制位置必须显式给：pydoll 的默认探测只认 /usr/bin/google-chrome*，
  本镜像用的是 /usr/bin/chrome 软链，不设 binary_location 会直接报找不到浏览器。
- ``_setup_user_dir()`` 发现参数里已有 --user-data-dir 就跳过，不会另建临时目录，
  更不会在 stop() 时删掉我们的持久目录。
- ``close()`` 只关 WebSocket 连接，不杀进程；``stop()`` 才发 Browser.close + 结束进程。
  所以启动成功后立刻 close()，把页面端点完整让给 manager / 外部客户端
  （Chrome 的 /devtools/page/<id> 端点同一时刻只接受一个客户端）。
- Chrome 的 stdout 被重定向到 DEVNULL、stderr 进 pydoll 的 debug 日志，默认看不到；
  排障时把 PYDOLL_VERBOSE=1 打开即可看到原始 stderr。

与 start.sh 直接启动的等价性
---------------------------
直接启动时 chrome 是 start.sh 的子进程，chrome 一死 ``wait -n`` 立刻返回、容器重启。
换成 pydoll 后 python 成了父进程，光等 SIGTERM 会让「容器活着但浏览器已死」的实例
一直显示运行中。所以这里额外定时探测 CDP 端点，连续失败即主动退出，把「浏览器挂了
就重建容器」的语义补回来。
"""

import asyncio
import os
import signal
import sys

ARGS_FILE = os.environ.get("PYDOLL_ARGS_FILE", "/tmp/pydoll_chrome_args.txt")
BIN = os.environ.get("PYDOLL_BIN", "/usr/bin/chrome")
PORT = int(os.environ.get("PYDOLL_PORT", "9223"))
START_TIMEOUT = int(os.environ.get("PYDOLL_START_TIMEOUT", "20"))
VERBOSE = os.environ.get("PYDOLL_VERBOSE", "").strip().lower() not in ("", "0", "false", "no")

# 存活探测：每 PROBE_INTERVAL 秒打一次 /json/version，连续 PROBE_MAX_MISS 次失败即退出。
PROBE_INTERVAL = float(os.environ.get("PYDOLL_PROBE_INTERVAL", "10"))
PROBE_MAX_MISS = max(1, int(os.environ.get("PYDOLL_PROBE_MAX_MISS", "3")))
PROBE_TIMEOUT = float(os.environ.get("PYDOLL_PROBE_TIMEOUT", "3"))

# pydoll 自己会注入的参数，清单里必须先剔除：
#   --remote-debugging-port=<端口>      由 connection_port 拼（start_browser_process）
#   --no-first-run / --no-default-browser-check
#                                       ChromiumOptionsManager.add_default_arguments()
# pydoll 的 add_argument 对重复参数直接抛 ArgumentAlreadyExistsInOptions，
# 而且这一步发生在 Chrome() 构造期（initialize_options），不是我们 try 得住的循环里，
# 所以必须在读清单时就把它们删掉——pydoll 会重新加上，最终命令行一致。
DROP_PREFIXES = ("--remote-debugging-port=",)
DROP_EXACT = ("--no-first-run", "--no-default-browser-check")

# 没给起始页时 Chrome 会打开 chrome://newtab，连带发出若干 Google 请求；
# 与 start.sh 直接启动时传的 about:blank 对齐，保持两种启动器行为一致。
DEFAULT_URL = "about:blank"


def setup_logging() -> None:
    """PYDOLL_VERBOSE=1 时把 pydoll 的 debug 日志（含 Chrome stderr）打到容器 stderr。"""
    if not VERBOSE:
        return
    import logging

    logging.basicConfig(
        level=logging.DEBUG,
        stream=sys.stderr,
        format="[pydoll] %(levelname)s %(name)s: %(message)s",
    )


def read_args() -> list:
    """读取 start.sh 写好的参数清单（每行一个参数）。"""
    try:
        with open(ARGS_FILE, encoding="utf-8") as f:
            lines = [line.rstrip("\n") for line in f]
    except FileNotFoundError:
        print(
            f"pydoll launcher: 参数文件不存在 {ARGS_FILE}，按空参数启动",
            file=sys.stderr,
            flush=True,
        )
        return [DEFAULT_URL]

    args = []
    for raw in lines:
        arg = raw.strip("\r\n")
        if not arg.strip():
            continue
        if arg.startswith(DROP_PREFIXES) or arg in DROP_EXACT:
            # 见文件顶部说明：这些参数 pydoll 会自己加上，重复会被它判成致命错误。
            continue
        args.append(arg)
    if DEFAULT_URL not in args:
        args.append(DEFAULT_URL)
    return args


async def _probe_once() -> bool:
    """问一次浏览器端点还活着没。用 /json/version，不建立 WS、不启用任何 CDP 域。"""

    def blocking() -> bool:
        import urllib.request

        url = f"http://127.0.0.1:{PORT}/json/version"
        try:
            with urllib.request.urlopen(url, timeout=PROBE_TIMEOUT) as resp:
                return int(getattr(resp, "status", 0) or 0) == 200
        except Exception:
            return False

    return await asyncio.to_thread(blocking)


async def watch_endpoint(stop_evt: asyncio.Event, dead_evt: asyncio.Event) -> None:
    """浏览器死了要能把容器带走：连续探测失败即标记 dead 并放行主流程退出。"""
    misses = 0
    while not stop_evt.is_set():
        await asyncio.sleep(PROBE_INTERVAL)
        if await _probe_once():
            misses = 0
            continue
        misses += 1
        print(
            f"pydoll launcher: CDP 探测失败 {misses}/{PROBE_MAX_MISS}",
            flush=True,
        )
        if misses >= PROBE_MAX_MISS:
            print("pydoll launcher: 浏览器已无响应，退出以触发容器重启", flush=True)
            dead_evt.set()
            stop_evt.set()
            return


def _install_signal_handlers(stop_evt: asyncio.Event) -> None:
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_evt.set)
        except (NotImplementedError, RuntimeError):
            # 极少数事件循环实现不支持，退化为等进程被 SIGKILL。
            pass


async def run() -> int:
    from pydoll.browser.chromium import Chrome
    from pydoll.browser.options import ChromiumOptions

    args = read_args()
    opts = ChromiumOptions()
    opts.binary_location = BIN
    opts.start_timeout = START_TIMEOUT
    for arg in args:
        try:
            opts.add_argument(arg)
        except Exception:
            # 重复参数不致命（add_argument 会抛 ArgumentAlreadyExistsInOptions），跳过。
            continue

    print(
        f"=== pydoll launcher: bin={BIN} port={PORT} "
        f"args={len(args)}(+pydoll 默认 2) timeout={START_TIMEOUT}s ===",
        flush=True,
    )

    browser = Chrome(options=opts, connection_port=PORT)
    tab = await browser.start()
    print(
        f"pydoll launcher: browser up on 127.0.0.1:{PORT} "
        f"tab={getattr(tab, 'target_id', '?')}",
        flush=True,
    )
    # 断开 pydoll 自己的 CDP 连接：浏览器进程继续运行、端口继续对外服务，
    # 但页面端点不再被本进程占用（否则 manager 的 DevTools 抢不到同一个 target）。
    await browser.close()

    stop = asyncio.Event()
    dead = asyncio.Event()
    _install_signal_handlers(stop)
    watcher = asyncio.ensure_future(watch_endpoint(stop, dead))
    try:
        await stop.wait()
    finally:
        watcher.cancel()

    if dead.is_set():
        # 浏览器已经死了，不再走优雅关闭，直接以非 0 退出让 restart_policy 重建。
        return 1

    print("pydoll launcher: stopping browser", flush=True)
    try:
        # 先发 Browser.close 让 chrome 自己收尾，失败则由 _release_browser 结束进程。
        await browser.stop()
    except Exception as exc:  # 尽力收尾，失败不阻塞退出
        print(f"pydoll launcher: stop() ignored: {exc}", file=sys.stderr, flush=True)
    return 0


def main() -> int:
    setup_logging()
    try:
        return asyncio.run(run())
    except Exception as exc:  # noqa: BLE001
        # 启动失败必须让 start.sh 的 wait -n 立刻感知，交给 restart_policy 重建，
        # 而不是留一个「容器活着但没有浏览器」的实例。
        print(
            f"pydoll launcher failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
