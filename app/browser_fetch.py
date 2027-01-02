#!/usr/bin/env python3
"""浏览器内核获取工具：下载 / 离线导入 Chrome for Testing，供无外网服务器与二进制部署使用。

设计目标（对应「浏览器可以分开下载应对无法访问外网的服务器，或者在二进制程序里面下载」）：
  - 联网机：`python browser_fetch.py download --mode full --out ./browser-bin`
    从 Chrome for Testing 官方源下载 zip，校验 SHA256（若提供），解压到版本化目录。
  - 无外网机：`python browser_fetch.py import ./chrome.zip --mode full --out ./browser-bin`
    从离线携带的 zip 导入，用同一套目录规范落地。
  - 两机共用同一套「版本化目录 + 可执行文件路径」约定，manager 的本地进程后端按约定查找。

纯标准库实现（urllib / zipfile / hashlib / argparse），零第三方依赖——这样它可以随二进制
一起分发，也能在只有 Python 的联网机上先跑一遍把内核带到内网。

安全：
  - 只接受 https:// 的下载源（Download URL 来自官方 JSON），禁止 file:// 与裸 http。
  - zip 解压做「路径穿越」防护（成员路径必须落在目标目录内，拒绝 .. 与绝对路径），
    并对符号链接成员跳过（Chrome 官方包用普通文件+可执行位，不需要 symlink）。
  - 写入用「临时目录 + 原子 rename」，解压失败不留半成品、不覆盖已装好的版本。

用法见 `python browser_fetch.py --help`；完整说明见 README「二进制部署」章节。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

# Chrome for Testing 官方元数据端点：给出各 stable 版本的 zip 下载地址。
CFTT_LAST_KNOWN = (
    "https://googlechromelabs.github.io/chrome-for-testing/"
    "last-known-good-versions-with-downloads.json"
)
CFTT_VERSIONS = (
    "https://googlechromelabs.github.io/chrome-for-testing/"
    "known-good-versions-with-downloads.json"
)
# 官方 bug 追踪起点（用于用户自查某版本是否 known-good）。
CHROME_FOR_TESTING_HOME = "https://googlechromelabs.github.io/chrome-for-testing/"

# 两种内核在官方 JSON 里的 platform key 与解压后的可执行相对路径。
MODE_KEYS = {
    "full": {"download_key": "chrome", "exe": "chrome-linux64/chrome"},
    "headless": {
        "download_key": "chrome-headless-shell",
        "exe": "chrome-headless-shell-linux64/chrome-headless-shell",
    },
}
# 本机平台 -> 官方 platform 名。二进制部署主要面向 linux64，但工具本身跨平台，
# 让联网机（可能 Windows/macOS）也能下载内核再拷贝到 Linux 服务器。
PLATFORM_ALIASES = {
    ("linux", "x86_64"): "linux64",
    ("linux", "amd64"): "linux64",
    ("win32", "amd64"): "win64",
    ("win32", "x86_64"): "win64",
    ("darwin", "arm64"): "mac-arm64",
    ("darwin", "x86_64"): "mac-x64",
}


def detect_platform(override=""):
    """返回官方 platform key。可用 --platform 覆盖（如联网 Win 机下载 Linux 内核）。"""
    if override:
        return override
    key = (sys.platform, os.uname().machine if hasattr(os, "uname") else "")
    machine = key[1]
    if sys.platform == "win32":
        machine = os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64").lower()
        return PLATFORM_ALIASES.get(("win32", machine), "win64")
    return PLATFORM_ALIASES.get((sys.platform, machine), "linux64")


_META_MAX_BYTES = 4 * 1024 * 1024   # 元数据 JSON 响应体上限，防异常大响应占满内存
_ZIP_MAX_BYTES = int(os.environ.get("BROWSER_DOWNLOAD_MAX_BYTES", str(1024 * 1024 * 1024)))


def _http_get(url, timeout=30):
    if not url.lower().startswith("https://"):
        raise ValueError("仅允许 https:// 下载源: " + str(url))
    req = urllib.request.Request(url, headers={"User-Agent": "cdp-browser-manager-fetch/1.0"})
    # 复用禁止降级重定向的 opener：默认处理器会把 https 重定向到 http 照样跟随。
    opener = urllib.request.build_opener(_HttpsOnlyRedirect())
    with opener.open(req, timeout=timeout) as resp:
        cl = int(resp.headers.get("Content-Length") or 0)
        if cl > _META_MAX_BYTES:
            raise ValueError("元数据响应过大: %d 字节" % cl)
        data = resp.read(_META_MAX_BYTES + 1)
        if len(data) > _META_MAX_BYTES:
            raise ValueError("元数据响应超过 %d 字节上限" % _META_MAX_BYTES)
        return data


def fetch_cftt_meta(url=CFTT_LAST_KNOWN):
    """读取官方 known-good JSON，返回解析后的 dict。"""
    return json.loads(_http_get(url).decode("utf-8"))


def select_download(meta, mode, platform):
    """从 CFTT meta 里挑出 (version, url)。版本来自 channels.Stable。"""
    if mode not in MODE_KEYS:
        raise ValueError("mode 必须是 full 或 headless: " + str(mode))
    dkey = MODE_KEYS[mode]["download_key"]
    version = (meta.get("channels") or {}).get("Stable", {}).get("version")
    if not version:
        raise ValueError("元数据里没有 Stable 版本")
    entries = (meta.get("channels") or {}).get("Stable", {}).get("downloads", {}).get(dkey, [])
    for ent in entries:
        if ent.get("platform") == platform and ent.get("url", "").startswith("https://"):
            return version, ent["url"]
    raise ValueError(f"没有找到 mode={mode} platform={platform} 的下载地址")


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _safe_members(zf, dest):
    """校验 zip 成员路径不越界、且跳过符号链接，返回可安全解压的成员列表。"""
    dest_resolved = dest.resolve()
    safe = []
    for info in zf.infolist():
        name = info.filename
        # 拒绝绝对路径与盘符
        if name.startswith("/") or name.startswith("\\") or (len(name) > 1 and name[1] == ":"):
            continue
        parts = name.replace("\\", "/").split("/")
        if ".." in parts:
            continue
        target = (dest_resolved / name).resolve()
        if dest_resolved not in target.parents and target != dest_resolved:
            continue
        # 外部属性高位表示符号链接（POSIX mode S_IFLNK=0o120000）
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            continue
        safe.append(info)
    return safe


def install_zip(zip_path, mode, out_dir, version, expected_sha256="", platform="linux64"):
    """把一个 chrome zip 解压安装到 <out_dir>/<mode>/<version>/。

    返回安装结果 dict（version / mode / install_dir / exe / sha256 / platform）。
    """
    zip_path = Path(zip_path)
    if not zip_path.is_file():
        raise FileNotFoundError("zip 不存在: " + str(zip_path))
    if mode not in MODE_KEYS:
        raise ValueError("mode 必须是 full 或 headless")
    # version 可能来自 HTTP 请求体：必须是单一安全路径段，禁止绝对路径与 .. 穿越。
    version = str(version or "").strip()
    if not version or version in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", version):
        raise ValueError("版本号不合法：仅允许字母、数字、点、下划线与连字符")
    if expected_sha256 and sha256_file(zip_path) != expected_sha256.lower():
        raise ValueError("SHA256 校验失败：文件与期望值不一致")

    out_root = Path(out_dir)
    target = out_root / mode / version
    # 纵深防御：解析后必须仍落在 <out_dir>/<mode> 之内，避免越界删除已有目录。
    mode_root = (out_root / mode).resolve()
    if target.resolve().parent != mode_root:
        raise ValueError("安装目标越界")
    out_root.mkdir(parents=True, exist_ok=True)
    # 已安装则视为幂等成功（校验可执行文件存在）。
    exe_rel = MODE_KEYS[mode]["exe"]
    if (target / exe_rel).is_file():
        return {
            "version": version, "mode": mode,
            "install_dir": str(target), "exe": str((target / exe_rel).resolve()),
            "sha256": expected_sha256, "platform": platform, "already_installed": True,
        }

    tmp = Path(tempfile.mkdtemp(prefix=".fetch-", dir=str(out_root)))
    try:
        import zipfile
        with zipfile.ZipFile(str(zip_path)) as zf:
            members = _safe_members(zf, tmp)
            if not members:
                raise ValueError("zip 里没有可安全解压的成员")
            zf.extractall(str(tmp), members=members)
        exe = tmp / exe_rel
        if not exe.is_file():
            raise ValueError("解压后找不到可执行文件: " + exe_rel)
        os.chmod(str(exe), os.stat(str(exe)).st_mode | 0o111)
        # crashpad_handler 也要可执行（Linux chrome 启动会 exec 它）
        for extra in ("chrome_crashpad_handler",):
            p = exe.parent / extra
            if p.is_file():
                os.chmod(str(p), p.stat().st_mode | 0o111)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.rmtree(str(target))
        os.replace(str(tmp), str(target))
        return {
            "version": version, "mode": mode,
            "install_dir": str(target), "exe": str((target / exe_rel).resolve()),
            "sha256": expected_sha256, "platform": platform, "already_installed": False,
        }
    finally:
        if tmp.exists():
            shutil.rmtree(str(tmp), ignore_errors=True)


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """禁止 HTTPS 源重定向到 http://，避免降级后下载未被校验的二进制。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not str(newurl).lower().startswith("https://"):
            raise ValueError("仅允许 https:// 重定向源: " + str(newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_zip(url, dest, timeout=60, progress=None):
    """流式下载到 dest（写到 dest.part 再 rename），可选进度回调 (downloaded, total)。"""
    if not url.lower().startswith("https://"):
        raise ValueError("仅允许 https:// 下载源: " + str(url))
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "cdp-browser-manager-fetch/1.0"})
    opener = urllib.request.build_opener(_HttpsOnlyRedirect())
    # 整次下载总时限：单次读取超时管不住「服务器持续慢慢吐数据」的长连接。
    deadline = time.monotonic() + max(300.0, float(timeout or 0) * 10)
    try:
        with opener.open(req, timeout=timeout) as resp, open(str(part), "wb") as f:
            total = int(resp.headers.get("Content-Length") or 0)
            if total > _ZIP_MAX_BYTES:
                raise ValueError("下载文件过大: %d 字节（上限 %d）" % (total, _ZIP_MAX_BYTES))
            done = 0
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("下载超时（超过总时限）")
                block = resp.read(1 << 20)
                if not block:
                    break
                done += len(block)
                if done > _ZIP_MAX_BYTES:
                    raise ValueError("下载文件超过 %d 字节上限" % _ZIP_MAX_BYTES)
                f.write(block)
                if progress:
                    progress(done, total)
        os.replace(str(part), str(dest))
    finally:
        if part.exists():
            part.unlink()


def version_sort_key(name):
    """点分数字版本排序键：按段数值比较，避免字典序把 99 排在 100 之后。"""
    parts = str(name).split(".")
    return tuple((1, int(p)) if p.isdigit() else (0, p) for p in parts)


def list_installed(out_dir):
    """列出已安装的内核版本（按版本号数值降序，最新在前）。"""
    root = Path(out_dir)
    result = []
    for mode in MODE_KEYS:
        mdir = root / mode
        if not mdir.is_dir():
            continue
        # 与文档/调用方预期一致：按版本号数值降序，最新在前
        for vdir in sorted(mdir.iterdir(), key=lambda p: version_sort_key(p.name), reverse=True):
            if not vdir.is_dir():
                continue
            exe_rel = MODE_KEYS[mode]["exe"]
            result.append({
                "mode": mode, "version": vdir.name,
                "exe": str((vdir / exe_rel).resolve()) if (vdir / exe_rel).is_file() else "",
                "complete": (vdir / exe_rel).is_file(),
            })
    return result


def _cli(argv=None):
    p = argparse.ArgumentParser(
        description="下载 / 导入 Chrome for Testing 浏览器内核（CDP 浏览器管理器）"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    dl = sub.add_parser("download", help="从官方源下载并解压安装内核")
    dl.add_argument("--mode", choices=list(MODE_KEYS), default="full")
    dl.add_argument("--platform", default="", help="覆盖平台 key，如 linux64/win64/mac-arm64")
    dl.add_argument("--out", default="./browser-bin", help="安装根目录")
    dl.add_argument("--version", default="", help="指定版本；留空=Stable 最新")
    dl.add_argument("--sha256", default="", help="下载 zip 的期望 SHA256（可选，安全加固）")
    dl.add_argument("--url", default="", help="覆盖 zip 下载地址（内网镜像），需为 https")

    im = sub.add_parser("import", help="从本地 zip 离线导入内核")
    im.add_argument("zip", help="本地 zip 路径")
    im.add_argument("--mode", choices=list(MODE_KEYS), default="full")
    im.add_argument("--out", default="./browser-bin", help="安装根目录")
    im.add_argument("--version", required=True, help="该 zip 对应的版本号（用于版本化目录）")
    im.add_argument("--sha256", default="", help="期望 SHA256（可选）")
    im.add_argument("--platform", default="linux64")

    ls = sub.add_parser("list", help="列出已安装内核")
    ls.add_argument("--out", default="./browser-bin")

    sh = sub.add_parser("sha256", help="计算本地文件 SHA256（便于离线校验）")
    sh.add_argument("file")

    a = p.parse_args(argv)
    if a.cmd == "sha256":
        print(sha256_file(a.file))
        return 0
    if a.cmd == "list":
        rows = list_installed(a.out)
        if not rows:
            print("尚未安装任何内核（安装根目录: %s）" % a.out)
        for r in rows:
            status = ("OK  " + r["exe"]) if r["complete"] else "不完整"
            print("%-8s %-16s %s" % (r["mode"], r["version"], status))
        return 0
    if a.cmd == "download":
        platform = detect_platform(a.platform)
        if a.url:
            if not a.url.startswith("https://"):
                p.error("--url 必须是 https:// 地址")
            version = a.version or "custom"
            url = a.url
        else:
            meta = fetch_cftt_meta()
            if a.version:
                # 指定版本时从全量 known-good 里找
                meta = fetch_cftt_meta(CFTT_VERSIONS)
                vers = [v for v in meta.get("channels", {}).values()
                        if v.get("version") == a.version]
                if not vers:
                    p.error("官方没有该版本: " + a.version)
                channel = vers[0]
                dkey = MODE_KEYS[a.mode]["download_key"]
                entries = channel.get("downloads", {}).get(dkey, [])
                url = next((e["url"] for e in entries if e.get("platform") == platform), "")
                if not url:
                    p.error("该版本没有对应平台的内核: " + platform)
                version = a.version
            else:
                version, url = select_download(meta, a.mode, platform)
        cache = Path(a.out) / ".cache"
        cache.mkdir(parents=True, exist_ok=True)
        zpath = cache / ("%s-%s-%s.zip" % (a.mode, version, platform))
        print("下载: %s" % url)
        def prog(done, total):
            if total:
                sys.stdout.write("\r  进度: %.1f / %.1f MB (%d%%)" %
                                 (done / 1048576, total / 1048576, done * 100 // total))
            else:
                sys.stdout.write("\r  进度: %.1f MB" % (done / 1048576))
            sys.stdout.flush()
        download_zip(url, str(zpath), progress=prog)
        print()
        if a.sha256:
            got = sha256_file(zpath)
            if got != a.sha256.lower():
                p.error("SHA256 不匹配: 期望 %s 实际 %s" % (a.sha256, got))
            print("SHA256 校验通过")
        res = install_zip(zpath, a.mode, a.out, version, a.sha256, platform)
        print("安装完成: %s" % res["exe"])
        zpath.unlink(missing_ok=True)
        return 0
    if a.cmd == "import":
        res = install_zip(a.zip, a.mode, a.out, a.version, a.sha256, a.platform)
        print("导入完成: %s" % res["exe"])
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(_cli())
