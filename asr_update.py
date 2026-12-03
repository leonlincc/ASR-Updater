import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

VERSION = "1.1.0"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")
HOSTS = [
    "https://dl.azreborn.com/update",
    "https://dl1.azreborn.com/update",
    "https://dl2.azreborn.com/update",
    "https://dl3.azreborn.com/update",
]
SEG_MIN = 2 * 1024 * 1024
SEG_PIECE = 1024 * 1024
MAX_WORKERS = 24
PRINT_LOCK = threading.Lock()
SEM = threading.Semaphore(16)
COUNTER = {"bytes": 0, "files": 0, "total": 0, "len": 0, "start": time.time()}
ERRORS = {"last": ""}
TRACK = {"lock": threading.Lock(), "items": {}, "height": 0, "fail": 0}
BLOCK = {"height": 0}
INTERACTIVE = False


def say(text):
    with PRINT_LOCK:
        print(text, flush=True)


def human(count):
    if count >= 1024 * 1024 * 1024:
        return "%.2fG" % (count / 1073741824.0)
    if count >= 1024 * 1024:
        return "%.1fM" % (count / 1048576.0)
    if count >= 1024:
        return "%.0fK" % (count / 1024.0)
    return "%dB" % count


def fmt_eta(seconds):
    if seconds <= 0:
        return "预计 --:--"
    if seconds > 3600:
        return "预计 %d:%02d:%02d" % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)
    return "预计 %d:%02d" % (seconds // 60, seconds % 60)


def track_bump(digest, count):
    with TRACK["lock"]:
        item = TRACK["items"].get(digest)
        if item is not None:
            item["done"] += count


def track_error(digest, text):
    with TRACK["lock"]:
        item = TRACK["items"].get(digest)
        if item is not None:
            item["error"] = text


def track_state(digest, state):
    with TRACK["lock"]:
        item = TRACK["items"].get(digest)
        if item is not None:
            item["state"] = state
            if state == "done":
                item["done"] = item["size"]
                item["finish"] = time.time()


def ansi_on():
    try:
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.GetStdHandle(-11)
        mode = ctypes.c_uint()
        kernel.GetConsoleMode(handle, ctypes.byref(mode))
        kernel.SetConsoleMode(handle, mode.value | 0x0004)
        return True
    except Exception:
        return False


def render_progress():
    rows, header, footer = [], "", ""
    with TRACK["lock"]:
        items = list(TRACK["items"].values())
        now = time.time()
        for item in items:
            span = now - item["last"]
            if span >= 0.3:
                item["rate"] = (item["done"] - item["last_done"]) / span
                item["last_done"] = item["done"]
                item["last"] = now
    done_items = [x for x in items if x["state"] == "done"]
    run_items = [x for x in items if x["state"] == "run"]
    fail_items = [x for x in items if x["state"] == "fail"]
    done_bytes = sum(x["done"] for x in items)
    total_bytes = sum(x["size"] for x in items)
    speed = sum(x["rate"] for x in run_items)
    queue = len(items) - len(done_items) - len(run_items) - len(fail_items)
    header = "待下载文件 %d/%d   总速度 %.2f MB/s   剩余 %s   %s" % (
        len(done_items), len(items), speed / 1048576,
        human(max(total_bytes - done_bytes, 0)),
        fmt_eta((total_bytes - done_bytes) / speed if speed > 0.3 else 0))
    cols = max(90, shutil.get_terminal_size((110, 30)).columns)
    for item in sorted(run_items, key=lambda x: -(x["size"] - x["done"]))[:10]:
        rows.append(item_row(item, cols))
    for item in sorted(done_items, key=lambda x: -x.get("finish", 0))[:4]:
        rows.append(item_row(item, cols))
    footer = "在跑 %d 个文件  ·  队列 %d  ·  失败 %d" % (len(run_items), queue, len(fail_items))
    block = [header] + rows + [footer]
    with PRINT_LOCK:
        out = sys.stdout
        if BLOCK["height"]:
            out.write("\x1b[%dA" % BLOCK["height"])
        for line in block:
            out.write("\x1b[2K" + line[:cols] + "\n")
        if BLOCK["height"] > len(block):
            out.write("\x1b[J")
        out.flush()
        BLOCK["height"] = len(block)


def item_row(item, cols):
    name = item["path"]
    keep = max(cols - 42, 24)
    if len(name) > keep:
        name = "..." + name[len(name) - keep + 3:]
    pct = 100.0 if item["state"] == "done" else min(99.0, item["done"] * 100.0 / max(item["size"], 1))
    return "  %-*s %6.1f%%  %6.2f MB/s  %s/%s" % (
        keep, name, pct, item["rate"] / 1048576, human(item["done"]), human(item["size"]))


def start_progress(stop):
    def loop():
        while not stop.is_set():
            try:
                render_progress()
            except Exception:
                return
            stop.wait(0.5)
    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread


def clear_progress():
    with PRINT_LOCK:
        if BLOCK["height"]:
            sys.stdout.write("\x1b[%dA\x1b[J" % BLOCK["height"])
            sys.stdout.flush()
            BLOCK["height"] = 0


def prepare_track(need):
    with TRACK["lock"]:
        TRACK["items"] = {}
        for item in need:
            TRACK["items"][item["hash"]] = {
                "path": item["path"], "size": item["size"], "done": 0,
                "state": "queue", "last": time.time(), "last_done": 0,
                "rate": 0.0, "finish": 0.0, "error": "",
            }


def show_pending(need):
    total = sum(item["size"] for item in need)
    if len(need) <= 50:
        say("待下载清单（%d 个，共 %s）：" % (len(need), human(total)))
        for item in need:
            say("  %9s  %s" % (human(item["size"]), item["path"]))
        return
    say("待下载清单：%d 个，共 %s，下面只列最大的 20 个，完整清单写入 待下载清单.txt" % (
        len(need), human(total)))
    for item in sorted(need, key=lambda x: -x["size"])[:20]:
        say("  %9s  %s" % (human(item["size"]), item["path"]))
    path = os.path.join(app_dir(), "待下载清单.txt")
    try:
        with open(path, "w", encoding="utf-8") as handle:
            for item in sorted(need, key=lambda x: -x["size"]):
                handle.write("%12d  %s\n" % (item["size"], item["path"]))
        say("完整清单：%s" % path)
    except Exception as error:
        say("清单写入失败：%s" % error)



def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def find_game(explicit):
    if explicit:
        return explicit
    here = app_dir()
    for cand in (here, os.path.dirname(here), r"D:\Games\Azeroth Survivors"):
        if cand and os.path.isfile(os.path.join(cand, "AzerothSurvivorsLauncher.exe")):
            return cand
    return r"D:\Games\Azeroth Survivors"


def find_zstd():
    here = app_dir()
    bundled = getattr(sys, "_MEIPASS", None)
    cands = []
    if bundled:
        cands.append(os.path.join(bundled, "zstd.exe"))
    cands.extend((os.path.join(here, "zstd.exe"),
                  os.path.join(here, "tools", "zstd.exe"),
                  shutil.which("zstd")))
    for cand in cands:
        if cand and os.path.exists(cand):
            return cand
    return None


def launcher_running():
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True)
        return b"AzerothSurvivorsLauncher" in out.stdout
    except Exception:
        return False


def get(url, dest, rng=None, retries=3, timeout=90, on_read=None):
    for attempt in range(retries):
        written = 0
        try:
            headers = {"User-Agent": UA}
            if rng:
                headers["Range"] = "bytes=%d-%d" % (rng[0], rng[1])
            req = urllib.request.Request(url, headers=headers)
            SEM.acquire()
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
                    while True:
                        block = resp.read(262144)
                        if not block:
                            break
                        out.write(block)
                        written += len(block)
                        if on_read:
                            on_read(len(block))
            finally:
                SEM.release()
            if rng and os.path.getsize(dest) != rng[1] - rng[0] + 1:
                raise IOError("range short")
            return True
        except Exception:
            if on_read and written:
                on_read(-written)
            if attempt == retries - 1:
                return False
            time.sleep(1 + attempt)
    return False


def object_length(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=45) as resp:
            span = resp.headers.get("Content-Range") or ""
            if "/" in span:
                return int(span.rsplit("/", 1)[1])
    except Exception:
        return 0
    return 0


def load_manifest(host, timeout=10):
    try:
        req = urllib.request.Request(host + "/manifest.json", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except Exception:
        return None


def candidates(args):
    picked = []
    extra = args.host or os.environ.get("ASR_HOST")
    if extra:
        for part in extra.split(","):
            part = part.strip().rstrip("/")
            if part and not part.startswith("http"):
                part = "https://" + part
            if part:
                picked.append(part)
    for host in HOSTS:
        if host not in picked:
            picked.append(host)
    return picked


def bench(host, sample_url, size=1048576):
    tmp = tempfile.mkdtemp(prefix="asr-bench-")
    path = os.path.join(tmp, "probe.bin")
    started = time.time()
    ok = get(sample_url, path, (0, size - 1), retries=1, timeout=20)
    elapsed = time.time() - started
    try:
        moved = os.path.getsize(path)
    except OSError:
        moved = 0
    shutil.rmtree(tmp, ignore_errors=True)
    if not ok or moved <= 0 or elapsed <= 0:
        return 0.0
    return moved / elapsed


def race_workers(sample_url, ranges):
    tmp = tempfile.mkdtemp(prefix="asr-race-")
    started = time.time()
    jobs = []
    with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
        for index, span in enumerate(ranges):
            dest = os.path.join(tmp, "p%d.bin" % index)
            jobs.append(pool.submit(get, sample_url, dest, span, 1, 15))
        all(job.result() for job in jobs)
    elapsed = time.time() - started
    moved = 0
    for name in os.listdir(tmp):
        try:
            moved += os.path.getsize(os.path.join(tmp, name))
        except OSError:
            pass
    shutil.rmtree(tmp, ignore_errors=True)
    if elapsed <= 0:
        return 0.0
    return moved / elapsed


def tune_workers(host, sample_url):
    best_n, best_speed = 1, bench(host, sample_url)
    for width in (4, 8, 16, MAX_WORKERS):
        step = 1048576
        ranges = []
        for index in range(width):
            start = index * step
            ranges.append((start, start + step - 1))
        speed = race_workers(sample_url, ranges)
        if speed > best_speed * 1.05:
            best_n, best_speed = width, speed
    return best_n, best_speed


def split_ranges(total, parts):
    step = total // parts + 1
    spans = []
    for index in range(parts):
        start = index * step
        end = min(total, (index + 1) * step) - 1
        if start > end:
            break
        spans.append((start, end))
    return spans


def fetch_entry(entry, hosts, width, tmpdir, on_read=None):
    digest = entry["hash"]
    tail = "objects/%s/%s" % (digest[:2], digest)
    urls = ["%s/%s" % (host, tail) for host in hosts]
    compressed = os.path.join(tmpdir, digest + ".zst")
    counted = [0]

    def sink(count):
        counted[0] += count
        if on_read:
            on_read(count)

    total = 0
    for url in urls:
        total = object_length(url)
        if total:
            break
    if total >= SEG_MIN:
        pieces = int(total / SEG_PIECE) + (1 if total % SEG_PIECE else 0)
        spans = split_ranges(total, max(2, min(width, pieces, 16)))
        parts = []
        for index, span in enumerate(spans):
            dest = os.path.join(tmpdir, "%s.%03d" % (digest, index))
            parts.append((urls[index % len(urls)], dest, span))
        with ThreadPoolExecutor(max_workers=len(parts)) as pool:
            jobs = [pool.submit(get, url, dest, span, 4, 120, sink) for url, dest, span in parts]
            done = all(job.result() for job in jobs)
        if done:
            with open(compressed, "wb") as out:
                for _, src, _ in parts:
                    with open(src, "rb") as part:
                        shutil.copyfileobj(part, out, 1048576)
                    try:
                        os.remove(src)
                    except OSError:
                        pass
            if os.path.getsize(compressed) == total:
                return True
        for _, src, _ in parts:
            try:
                os.remove(src)
            except OSError:
                pass
        if counted[0]:
            sink(-counted[0])
    for url in urls:
        if get(url, compressed, None, 4, 120, sink):
            return True
    return False


def decode(zstd, compressed, raw, size):
    check = subprocess.run([zstd, "-t", compressed], capture_output=True)
    if check.returncode != 0:
        return False
    result = subprocess.run([zstd, "-d", "-q", "-f", "-o", raw, compressed], capture_output=True)
    if result.returncode != 0:
        return False
    return os.path.getsize(raw) == size


def worker(zstd, staging, tmpdir, entry, hosts, width):
    digest = entry["hash"]
    size = entry["size"]
    dest = os.path.join(staging, digest)
    if os.path.exists(dest) and os.path.getsize(dest) == size:
        track_state(digest, "done")
        COUNTER["bytes"] += size
        COUNTER["files"] += 1
        return "skip"
    compressed = os.path.join(tmpdir, digest + ".zst")
    raw = os.path.join(tmpdir, digest + ".raw")
    track_state(digest, "run")
    try:
        if not fetch_entry(entry, hosts, width, tmpdir, lambda n: track_bump(digest, n)):
            track_state(digest, "fail")
            track_error(digest, ERRORS["last"])
            if not INTERACTIVE:
                say("  下载失败 %s  (%s)" % (entry["path"], ERRORS["last"]))
            return "fail"
        if not decode(zstd, compressed, raw, size):
            track_state(digest, "fail")
            track_error(digest, "解压或大小校验失败")
            if not INTERACTIVE:
                say("  解压校验失败 %s" % entry["path"])
            return "fail"
        os.replace(raw, dest)
        track_state(digest, "done")
        COUNTER["bytes"] += size
        COUNTER["files"] += 1
        if not INTERACTIVE:
            span = time.time() - COUNTER["start"]
            rate = COUNTER["bytes"] / 1048576 / max(span, 1)
            pct = COUNTER["bytes"] * 100 / max(COUNTER["total"], 1)
            say("  [%3d/%3d] %5.1f%%  %5.2fMB/s  %s" % (
                COUNTER["files"], COUNTER["len"], pct, rate, entry["path"][:50]))
        return "ok"
    finally:
        for path in (compressed, raw):
            try:
                os.remove(path)
            except OSError:
                pass


def self_test(zstd, manifest, hosts):
    biggest = max(manifest["files"], key=lambda f: f["size"])
    sample = min(manifest["files"], key=lambda f: abs(f["size"] - 3145728))
    tmpdir = tempfile.mkdtemp(prefix="asr-test-")
    try:
        for url in ["%s/objects/%s/%s" % (host, sample["hash"][:2], sample["hash"]) for host in hosts]:
            compressed = os.path.join(tmpdir, sample["hash"] + ".zst")
            if not get(url, compressed, None, 2, 30):
                continue
            raw = os.path.join(tmpdir, sample["hash"] + ".raw")
            if decode(zstd, compressed, raw, sample["size"]):
                say("自检通过：%s  %d 字节  校验一致" % (sample["path"], sample["size"]))
                return 0
            say("自检失败：解压或大小不符 %s" % sample["path"])
            return 1
        say("自检失败：所有下载源都取不到样本")
        return 1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def done(game, args):
    exe = os.path.join(game, "AzerothSurvivorsLauncher.exe")
    if args.dry_run or args.no_launch:
        return 0
    say("")
    say("预下载完成，启动器会直接使用这些文件。")
    if not os.path.isfile(exe):
        say("找不到启动器，请手动打开。")
        return 0
    if args.pipe:
        try:
            subprocess.Popen([exe], cwd=game)
        except Exception as error:
            say("启动失败：%s" % error)
        return 0
    say("按回车打开启动器（输入 n 留在原地）")
    try:
        answer = input().strip().lower()
    except EOFError:
        return 0
    if answer == "n":
        return 0
    try:
        subprocess.Popen([exe], cwd=game)
    except Exception as error:
        say("启动失败：%s" % error)
    return 0


def pause(code):
    if "--pipe" in sys.argv:
        return code
    try:
        input("\n按回车退出 ...")
    except EOFError:
        pass
    return code


def main():
    global SEM, INTERACTIVE
    parser = argparse.ArgumentParser()
    parser.add_argument("--game", default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--workers", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-launch", action="store_true")
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--pipe", action="store_true")
    args = parser.parse_args()

    say("=" * 60)
    say(" ASR 更新加速器  v%s" % VERSION)
    say("=" * 60)

    game = find_game(args.game)
    say(" 游戏目录: %s" % game)
    if not os.path.isdir(game):
        say("找不到游戏目录，请把本程序放进游戏文件夹里。")
        return pause(1)

    while launcher_running() and not args.force:
        say("")
        say("启动器正在运行，请先完全关闭 AzerothSurvivorsLauncher.exe，再按回车继续（q 退出）")
        if not sys.stdin or not sys.stdin.isatty():
            say("当前不是交互终端，已退出。")
            return 1
        if input().strip().lower() == "q":
            return 0

    staging = os.path.join(game, ".azs", "staging")
    os.makedirs(staging, exist_ok=True)

    zstd = find_zstd()
    if not zstd:
        say("缺少 zstd.exe，请与本程序放在同一目录。")
        return pause(1)

    pool = candidates(args)
    say("")
    say("探测下载源 ...")
    manifests = []
    for host in pool:
        data = load_manifest(host, timeout=8)
        if data:
            manifests.append((host, data))
            say("  %-38s 可用  版本 %s" % (host, data["version"]))
        else:
            say("  %-38s 不可用" % host)
    if not manifests:
        say("所有下载源都不可用，稍后再试。")
        return pause(1)
    host, manifest = manifests[0]

    if args.test:
        hosts_all = [item[0] for item in manifests]
        return self_test(zstd, manifest, hosts_all)

    need = []
    have = staged = 0
    for item in manifest["files"]:
        local = os.path.join(game, item["path"].replace("/", os.sep))
        if os.path.exists(local) and os.path.getsize(local) == item["size"]:
            have += 1
            continue
        cached = os.path.join(staging, item["hash"])
        if os.path.exists(cached) and os.path.getsize(cached) == item["size"]:
            staged += 1
            continue
        need.append(item)

    total = sum(item["size"] for item in need)
    COUNTER["total"] = total
    COUNTER["len"] = len(need)
    say("")
    say("线上版本 %s  共 %d 个文件" % (manifest["version"], len(manifest["files"])))
    say("已就位 %d 个，已预下载 %d 个，待下载 %d 个（%.0f MB）" % (
        have, staged, len(need), total / 1048576))

    if not need:
        say("已经是最新版本，直接开启动器就行。")
        return done(game, args)
    if args.dry_run:
        return 0

    say("")
    biggest = max(manifest["files"], key=lambda f: f["size"])
    tail = "objects/%s/%s" % (biggest["hash"][:2], biggest["hash"])
    hosts_ok = [item[0] for item in manifests]
    if total < 33554432 or args.workers > 0:
        width = args.workers if args.workers > 0 else 8
        say("小批量更新，跳过测速，固定 %d 并发。" % width)
    else:
        say("测速选路 ...")
        ranked = []
        for name in hosts_ok:
            speed = bench(name, "%s/%s" % (name, tail))
            if speed > 0:
                ranked.append((speed, name))
                say("  %-38s %.2f MB/s" % (name, speed / 1048576))
        ranked.sort(reverse=True)
        if ranked:
            hosts_ok = [name for _, name in ranked]
            width, speed = tune_workers(hosts_ok[0], "%s/%s" % (hosts_ok[0], tail))
            say("  并发测试：%d 条连接最优，实测 %.2f MB/s" % (width, speed / 1048576))
        else:
            width = 8
            say("测速失败，退回默认源。")
    wide = max(1, min(MAX_WORKERS, width))
    SEM = threading.Semaphore(wide)
    say("")
    say("启用策略：%d 并发，%d 个源%s" % (
        wide, len(hosts_ok), "（分片轮流取）" if len(hosts_ok) > 1 else ""))
    COUNTER["start"] = time.time()

    need.sort(key=lambda x: -x["size"])
    prepare_track(need)
    INTERACTIVE = sys.stdout.isatty() and not args.pipe
    if INTERACTIVE:
        ansi_on()
    show_pending(need)
    stop = threading.Event()
    spinner = start_progress(stop) if INTERACTIVE else None
    tmpdir = tempfile.mkdtemp(prefix="asr-stage-")
    failed = []
    with ThreadPoolExecutor(max_workers=wide) as pool_exec:
        futures = {pool_exec.submit(worker, zstd, staging, tmpdir, item, hosts_ok, wide): item
                   for item in need}
        for future in as_completed(futures):
            if future.result() == "fail":
                failed.append(futures[future]["path"])
    stop.set()
    if spinner:
        spinner.join(timeout=1.0)
        clear_progress()

    elapsed = time.time() - COUNTER["start"]
    say("")
    say("完成 %d/%d 个，用时 %.1f 分钟，平均 %.2f MB/s" % (
        COUNTER["files"], COUNTER["len"], elapsed / 60,
        COUNTER["bytes"] / 1048576 / max(elapsed, 1)))
    if failed:
        say("失败 %d 个，启动器会自动补：%s" % (len(failed), ", ".join(failed[:5])))
        with TRACK["lock"]:
            reasons = sorted({x.get("error", "") for x in TRACK["items"].values()
                              if x["state"] == "fail" and x.get("error")})
        if reasons:
            say("失败原因：%s" % " / ".join(reasons[:3]))
        say("网络不稳时重跑一次即可继续补，已完成的不会重下。")
    shutil.rmtree(tmpdir, ignore_errors=True)
    return done(game, args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("")
        say("已中断，已下好的部分保留在 staging 里。")
        sys.exit(130)








