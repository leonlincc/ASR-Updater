import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed, wait as futures_wait

try:
    import zstandard
except Exception:
    zstandard = None

try:
    import blake3 as _blake3
except Exception:
    _blake3 = None

VERSION = "1.2.4"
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
RACE_BYTES = 128 * 1024
PROBE_TIMEOUT = 2
PRINT_LOCK = threading.Lock()
SEM = threading.Semaphore(16)
COUNTER = {"bytes": 0, "files": 0, "total": 0, "len": 0, "start": time.time()}
ERRORS = {"last": ""}
TRACK = {"lock": threading.Lock(), "items": {}, "height": 0, "fail": 0,
         "g": {"bytes": 0, "time": time.time(), "rate": 0.0}}
BLOCK = {"height": 0}
INTERACTIVE = False
HASH = {"cache": {}}
HOST_HEALTH = {}


def say(text):
    with PRINT_LOCK:
        print(text, flush=True)


def host_key(url):
    for host in HOSTS:
        if url.startswith(host):
            return host
    return url.split("/update/")[0]


def note_host(url, ok):
    key = host_key(url)
    with TRACK["lock"]:
        cell = HOST_HEALTH.setdefault(key, {"ok": 0, "bad": 0})
        if ok:
            cell["ok"] += 1
            cell["bad"] = 0
        else:
            cell["bad"] += 1


def best_url(pool):
    with TRACK["lock"]:
        return min(pool, key=lambda url: HOST_HEALTH.get(host_key(url), {"bad": 0})["bad"])


def digest_of(path, size):
    key = (path, size)
    cached = HASH["cache"].get(key)
    if cached is not None:
        return cached
    if _blake3 is None:
        return None
    try:
        hasher = _blake3.blake3()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                hasher.update(block)
        value = hasher.hexdigest()
    except OSError:
        return None
    HASH["cache"][key] = value
    return value


def satisfied(path, item):
    if not os.path.exists(path) or os.path.getsize(path) != item["size"]:
        return False
    got = digest_of(path, item["size"])
    return True if got is None else got == item["hash"]


def installed_hashes(game):
    try:
        with open(os.path.join(game, ".azs", "installed.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return {entry["path"]: entry["hash"] for entry in data.get("files", [])}
    except Exception:
        return {}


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
        moved = sum(x["done"] for x in items)
        gauge = TRACK["g"]
        span = now - gauge["time"]
        if span >= 0.4:
            gauge["rate"] = (moved - gauge["bytes"]) / span
            gauge["bytes"] = moved
            gauge["time"] = now
    total_rate = gauge["rate"]
    done_items = [x for x in items if x["state"] == "done"]
    post_items = [x for x in items if x["state"] == "post"]
    run_items = [x for x in items if x["state"] == "run"]
    fail_items = [x for x in items if x["state"] == "fail"]
    done_bytes = sum(x["done"] for x in items)
    total_bytes = sum(x["size"] for x in items)
    speed = max(sum(x["rate"] for x in run_items), total_rate)
    queue = len(items) - len(done_items) - len(post_items) - len(run_items) - len(fail_items)
    header = "待下载文件 %d/%d   总速度 %.2f MB/s   剩余 %s   %s" % (
        len(done_items) + len(post_items), len(items), speed / 1048576,
        human(max(total_bytes - done_bytes, 0)),
        fmt_eta((total_bytes - done_bytes) / speed if speed > 0.3 else 0))
    cols = max(90, shutil.get_terminal_size((110, 30)).columns)
    for item in sorted(run_items, key=lambda x: -(x["size"] - x["done"]))[:8]:
        rows.append(item_row(item, cols))
    for item in sorted(post_items, key=lambda x: -x["size"])[:3]:
        rows.append(item_row(item, cols))
    for item in sorted(done_items, key=lambda x: -x.get("finish", 0))[:3]:
        rows.append(item_row(item, cols))
    footer = "在跑 %d 个文件  ·  校验中 %d  ·  队列 %d  ·  失败 %d" % (
        len(run_items), len(post_items), queue, len(fail_items))
    block = [header] + rows + [footer]
    if fail_items:
        counts = {}
        for item in fail_items:
            key = (item.get("error") or "未知原因").strip()
            if len(key) > 46:
                key = key[:46] + "…"
            counts[key] = counts.get(key, 0) + 1
        top = sorted(counts.items(), key=lambda pair: -pair[1])[:2]
        block.append("  失败原因: " + " · ".join("%s ×%d" % (text, count) for text, count in top))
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
    pct = 100.0 if item["state"] in ("done", "post") else min(
        99.0, item["done"] * 100.0 / max(item["size"], 1))
    if item["state"] == "post":
        return "  %-*s %6.1f%%  解压校验中  %s/%s" % (
            keep, name, pct, human(item["done"]), human(item["size"]))
    speed = 0.0 if item["state"] == "done" else item["rate"]
    return "  %-*s %6.1f%%  %6.2f MB/s  %s/%s" % (
        keep, name, pct, speed / 1048576, human(item["done"]), human(item["size"]))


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
        TRACK["g"] = {"bytes": 0, "time": time.time(), "rate": 0.0}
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


def get(url, dest, rng=None, retries=3, timeout=90, on_read=None, pool=None):
    for attempt in range(retries):
        written = 0
        target = best_url(pool) if pool else url
        try:
            headers = {"User-Agent": UA}
            if rng:
                headers["Range"] = "bytes=%d-%d" % (rng[0], rng[1])
            req = urllib.request.Request(target, headers=headers)
            SEM.acquire()
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
                    code = resp.status
                    if rng and code != 206:
                        raise IOError("源不支持分段，返回 %d" % code)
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
                raise IOError("分段长度不符，收到 %d 字节" % os.path.getsize(dest))
            note_host(target, True)
            return True
        except Exception as error:
            note_host(target, False)
            ERRORS["last"] = "%s: %s" % (type(error).__name__, error)
            if on_read and written:
                on_read(-written)
            if attempt == retries - 1:
                return False
            time.sleep(min(1 + attempt + random.random(), 6.0))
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


def tick(text):
    if not sys.stdout.isatty():
        return
    with PRINT_LOCK:
        sys.stdout.write("\r\x1b[K" + text)
        sys.stdout.flush()


def tick_clear():
    if not sys.stdout.isatty():
        return
    with PRINT_LOCK:
        sys.stdout.write("\r\x1b[K")
        sys.stdout.flush()


def probe_manifests(hosts, timeout):
    found = {}
    guard = threading.Lock()

    def task(name):
        data = load_manifest(name, timeout=timeout)
        if data:
            with guard:
                found[name] = data

    pool = ThreadPoolExecutor(max_workers=max(1, len(hosts)))
    jobs = [pool.submit(task, name) for name in hosts]
    started = time.time()
    while time.time() - started < timeout:
        futures_wait(jobs, timeout=0.2)
        if all(job.done() for job in jobs):
            break
        with guard:
            hits = len(found)
        tick("  探测中 %.1fs/%ds   已响应 %d/%d" % (
            time.time() - started, timeout, hits, len(hosts)))
    futures_wait(jobs, timeout=0.5)
    pool.shutdown(wait=False, cancel_futures=True)
    tick_clear()
    with guard:
        return [(name, found[name]) for name in hosts if name in found]


def probe_streams(targets, deadline):
    meters = {}
    guard = threading.Lock()
    tmp = tempfile.mkdtemp(prefix="asr-probe-")

    def task(index, name, url, size):
        path = os.path.join(tmp, "s%d.bin" % index)
        meter = {"bytes": 0, "size": 0, "speed": 0.0, "elapsed": 0.001}
        with guard:
            meters[name] = meter
        span = (0, size - 1) if size and size > 0 else None

        def count(read):
            if read > 0:
                with guard:
                    meter["bytes"] += read

        started = time.time()
        get(url, path, span, 1, max(1, int(deadline)), count)
        meter["elapsed"] = max(time.time() - started, 0.001)
        try:
            meter["size"] = os.path.getsize(path)
        except OSError:
            meter["size"] = 0
        meter["speed"] = meter["size"] / meter["elapsed"]

    pool = ThreadPoolExecutor(max_workers=max(1, len(targets)))
    jobs = [pool.submit(task, index, name, url, size)
            for index, (name, url, size) in enumerate(targets)]
    started = time.time()
    while time.time() - started < deadline:
        futures_wait(jobs, timeout=0.2)
        if all(job.done() for job in jobs):
            break
        with guard:
            moved = sum(item["bytes"] for item in meters.values())
        tick("  测速中 %.1fs/%ds   已收 %s" % (time.time() - started, deadline, human(moved)))
    futures_wait(jobs, timeout=1)
    pool.shutdown(wait=False, cancel_futures=True)
    tick_clear()
    shutil.rmtree(tmp, ignore_errors=True)
    with guard:
        return dict(meters)


def race_workers(sample_url, ranges, limit=2):
    tmp = tempfile.mkdtemp(prefix="asr-race-")
    started = time.time()
    pool = ThreadPoolExecutor(max_workers=len(ranges))
    jobs = [pool.submit(get, sample_url, os.path.join(tmp, "p%d.bin" % index),
                        span, 1, limit)
            for index, span in enumerate(ranges)]
    while time.time() - started < limit:
        futures_wait(jobs, timeout=0.2)
        if all(job.done() for job in jobs):
            break
        moved = 0
        for name in os.listdir(tmp):
            try:
                moved += os.path.getsize(os.path.join(tmp, name))
            except OSError:
                pass
        tick("  并发测试 %.1fs/%ds   已收 %s" % (time.time() - started, limit, human(moved)))
    futures_wait(jobs, timeout=0.5)
    pool.shutdown(wait=False, cancel_futures=True)
    tick_clear()
    elapsed = max(time.time() - started, 0.001)
    moved = 0
    for name in os.listdir(tmp):
        try:
            moved += os.path.getsize(os.path.join(tmp, name))
        except OSError:
            pass
    shutil.rmtree(tmp, ignore_errors=True)
    return moved / elapsed


def pick_width(base):
    mb = base / 1048576
    if mb >= 4.0:
        return 8
    if mb >= 1.0:
        return 12
    return 16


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


def fetch_entry(entry, hosts, width, tmpdir, on_read=None, single=False):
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
    if not single:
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
            pool = [urls[(index + offset) % len(urls)] for offset in range(len(urls))]
            parts.append((pool, dest, span))
        with ThreadPoolExecutor(max_workers=len(parts)) as pool_exec:
            jobs = [pool_exec.submit(get, pool[0], dest, span, 6, 120, sink, pool)
                    for pool, dest, span in parts]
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
    if get(urls[0], compressed, None, 6, 120, sink, pool=urls):
        return True
    return False


def decode(zstd, compressed, raw, size):
    try:
        with open(compressed, "rb") as probe:
            head = probe.read(16)
    except OSError:
        head = b""
    if head[:9].lower().startswith(b"<!doctype") or head[:5].lower().startswith(b"<html"):
        ERRORS["last"] = "源返回的是网页而不是文件（多半被限流）"
        return False
    if head[:4] != b"\x28\xb5\x2f\xfd":
        ERRORS["last"] = "数据不是 zstd 流，开头是 %s" % head[:6].hex()
        return False
    if zstandard is not None:
        try:
            with open(compressed, "rb") as src, open(raw, "wb") as out:
                zstandard.ZstdDecompressor().copy_stream(src, out)
            got = os.path.getsize(raw)
            if got == size:
                return True
            ERRORS["last"] = "解压后 %d 字节，清单写的 %d" % (got, size)
        except Exception as error:
            ERRORS["last"] = "zstd 解压失败：%s" % error
    if not zstd:
        return False
    check = subprocess.run([zstd, "-t", compressed], capture_output=True, timeout=300)
    if check.returncode != 0:
        ERRORS["last"] = "zstd 校验不通过"
        return False
    result = subprocess.run([zstd, "-d", "-q", "-f", "-o", raw, compressed],
                            capture_output=True, timeout=600)
    if result.returncode != 0:
        ERRORS["last"] = "zstd 解压返回 %d" % result.returncode
        return False
    got = os.path.getsize(raw)
    if got != size:
        ERRORS["last"] = "解压后 %d 字节，清单写的 %d" % (got, size)
        return False
    return True


def replace_into(raw, dest):
    last = None
    for attempt in range(8):
        try:
            os.replace(raw, dest)
            return True, ""
        except OSError as error:
            last = error
            time.sleep(0.4)
            if attempt >= 2:
                try:
                    if os.path.exists(dest) and os.path.getsize(dest) > 0:
                        os.remove(dest)
                except OSError:
                    pass
    return False, "%s" % last


def busy_pid(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except Exception:
        return 0
    try:
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
                             capture_output=True)
        return pid if str(pid).encode() in out.stdout else 0
    except Exception:
        return 0


def take_instance(folder):
    lock = os.path.join(folder, "updater.lock")
    for attempt in range(2):
        try:
            with open(lock, "x", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            return lock, True
        except FileExistsError:
            if attempt == 0 and not busy_pid(lock):
                try:
                    os.remove(lock)
                except OSError:
                    pass
                continue
            return lock, False
        except OSError:
            return None, True
    return lock, False


def drop_instance(lock):
    if not lock:
        return
    try:
        os.remove(lock)
    except OSError:
        pass


def preflight(need, hosts, sample=12, timeout=3):
    picks = random.sample(need, min(sample, len(need)))
    host = hosts[0]

    def one(entry):
        url = "%s/objects/%s/%s" % (host, entry["hash"][:2], entry["hash"])
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status in (200, 206)
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=min(8, len(picks))) as pool:
        results = list(pool.map(one, picks))
    bad = [entry for entry, ok in zip(picks, results) if not ok]
    return bad, len(picks)


def retry_failed(zstd, staging, tmpdir, entries, hosts, budget=300.0):
    still = []
    began = time.time()
    for index, entry in enumerate(entries):
        digest = entry["hash"]
        if time.time() - began > budget:
            still.extend(entries[index:])
            break
        with TRACK["lock"]:
            item = TRACK["items"].get(digest)
            if item is not None:
                item["state"] = "queue"
                item["done"] = 0
                item["rate"] = 0.0
                item["error"] = ""
        if not INTERACTIVE:
            say("  补下 %d/%d  %s" % (index + 1, len(entries), entry["path"]))
        if worker(zstd, staging, tmpdir, entry, hosts, 1, True) == "fail":
            still.append(entry)
    return still


def worker(zstd, staging, tmpdir, entry, hosts, width, single=False):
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
        if not fetch_entry(entry, hosts, width, tmpdir, lambda n: track_bump(digest, n), single):
            track_state(digest, "fail")
            track_error(digest, ERRORS["last"])
            if not INTERACTIVE:
                say("  下载失败 %s  (%s)" % (entry["path"], ERRORS["last"]))
            return "fail"
        track_state(digest, "post")
        if not decode(zstd, compressed, raw, size):
            track_state(digest, "fail")
            track_error(digest, ERRORS["last"])
            if not INTERACTIVE:
                say("  解压校验失败 %s  (%s)" % (entry["path"], ERRORS["last"]))
            return "fail"
        got = digest_of(raw, size)
        if got is not None and got != digest:
            track_state(digest, "fail")
            track_error(digest, "内容哈希与清单不符")
            if not INTERACTIVE:
                say("  内容不符 %s" % entry["path"])
            return "fail"
        ok, why = replace_into(raw, dest)
        if not ok:
            track_state(digest, "fail")
            track_error(digest, "写入 staging 失败，另一个更新器可能正在跑：%s" % why)
            if not INTERACTIVE:
                say("  写入失败 %s  (%s)" % (entry["path"], why))
            return "fail"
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


def done(game, args, rest=0):
    exe = os.path.join(game, "AzerothSurvivorsLauncher.exe")
    say("")
    say("-" * 60)
    if rest:
        say("还有 %d 个文件没下完，启动器会自己补，也可以重跑本工具接着补。" % rest)
    else:
        say("预下载完成，启动器会直接采用 staging 里的文件，只做校验和安装。")
    say("")
    say("下一步建议：")
    say("  1. 打开 AzerothSurvivorsLauncher.exe，点“更新”")
    say("  2. 启动器不再下载，直接从校验开始，通常几十秒装完")
    say("  3. 装完点“开始游戏”进入；本窗口这时可以随手关掉")
    say("  4. 若启动器还在下不少文件，说明清单又变了，关掉它重跑本工具")
    if rest:
        say("  5. 今天线路不好时，隔一会儿重跑一次，已完成的不会重下")
    say("")
    if args.dry_run or args.no_launch:
        say("本次指定了%s，不自动打开启动器。" % ("--dry-run" if args.dry_run else "--no-launch"))
        return pause(0) if not args.dry_run else 0
    if not os.path.isfile(exe):
        say("没找到 AzerothSurvivorsLauncher.exe，请手动到游戏目录打开。")
        return pause(0) if not args.pipe else 0
    if args.pipe:
        try:
            subprocess.Popen([exe], cwd=game)
            say("已打开启动器，点“更新”即可。")
        except Exception as error:
            say("启动失败：%s" % error)
        return 0
    say("回车 = 现在就打开启动器；输入 n = 只停在这里，我自己去开")
    try:
        answer = input().strip().lower()
    except EOFError:
        return 0
    if answer != "n":
        try:
            subprocess.Popen([exe], cwd=game)
            say("已打开启动器，点“更新”即可。")
        except Exception as error:
            say("启动失败：%s，请手动打开。" % error)
    return pause(0)


def pause(code):
    if "--pipe" in sys.argv:
        return code
    say("  窗口不会自己关，按回车关闭 ...")
    try:
        input()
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
    for name in os.listdir(staging):
        if not name.endswith(".part"):
            continue
        try:
            os.remove(os.path.join(staging, name))
        except OSError:
            pass

    lock, free = take_instance(os.path.join(game, ".azs"))
    if not free:
        say("")
        say("已经有一个更新器在跑。两个一起跑会互抢带宽，还会抢写 staging 导致报错。")
        say("等那个窗口跑完再来；确实要强制再来一份，先把那个窗口关掉。")
        return pause(1)
    import atexit
    atexit.register(drop_instance, lock)

    zstd = find_zstd()
    if not zstd and zstandard is None:
        say("缺少 zstd 解码组件（zstd.exe 或 zstandard 模块），请与本程序放在同一目录。")
        return pause(1)

    pool = candidates(args)
    say("")
    say("探测下载源（%d 个并行，最多 %d 秒）" % (len(pool), PROBE_TIMEOUT + 1))
    manifests = probe_manifests(pool, PROBE_TIMEOUT + 1)
    for host in pool:
        data = next((item[1] for item in manifests if item[0] == host), None)
        if data:
            say("  %-38s 可用  版本 %s" % (host, data["version"]))
        else:
            say("  %-38s 不可用" % host)
    if not manifests:
        say("  并行探测没拿到清单，再单独重试主源一次 ...")
        data = load_manifest(pool[0], timeout=10)
        if data:
            manifests = [(pool[0], data)]
            say("  %-38s 可用  版本 %s" % (pool[0], data["version"]))
    if not manifests:
        say("所有下载源都不可用，稍后再试。")
        return pause(1)
    host, manifest = manifests[0]

    if args.test:
        hosts_all = [item[0] for item in manifests]
        return self_test(zstd, manifest, hosts_all)

    need = []
    have = staged = 0
    installed = installed_hashes(game)
    for item in manifest["files"]:
        if installed.get(item["path"]) == item["hash"]:
            have += 1
            continue
        local = os.path.join(game, item["path"].replace("/", os.sep))
        if satisfied(local, item):
            have += 1
            continue
        cached = os.path.join(staging, item["hash"])
        if satisfied(cached, item):
            staged += 1
            continue
        if os.path.exists(cached):
            try:
                os.remove(cached)
            except OSError:
                pass
        need.append(item)

    seen = set()
    unique = []
    for item in need:
        if item["hash"] in seen:
            continue
        seen.add(item["hash"])
        unique.append(item)
    need = unique

    total = sum(item["size"] for item in need)
    COUNTER["total"] = total
    COUNTER["len"] = len(need)
    say("")
    say("线上版本 %s  共 %d 个文件" % (manifest["version"], len(manifest["files"])))
    say("已就位 %d 个，已预下载 %d 个，待下载 %d 个（%s）" % (
        have, staged, len(need), human(total)))

    if not need:
        say("已经是最新版本，直接开启动器就行。")
        return done(game, args)
    if args.dry_run:
        return 0

    say("")
    probe = None
    for item in manifest["files"]:
        if 3 * 1024 * 1024 <= item["size"] <= 9 * 1024 * 1024:
            probe = item
            break
    if probe is None:
        probe = min(manifest["files"], key=lambda f: abs(f["size"] - 4 * 1024 * 1024))
    tail = "objects/%s/%s" % (probe["hash"][:2], probe["hash"])
    hosts_ok = [item[0] for item in manifests]
    began = time.time()
    if total < 33554432:
        width = args.workers if args.workers > 0 else 8
        say("小批量更新，跳过测速，固定 %d 并发。" % width)
    elif args.workers > 0:
        width = args.workers
        say("按 --workers 指定，跳过测速，固定 %d 并发。" % width)
    else:
        say("测速选路：%d 个源同时测，总共 %.0f 秒，边测边报数" % (len(hosts_ok), PROBE_TIMEOUT))
        meters = probe_streams([(name, "%s/%s" % (name, tail), probe["size"])
                                for name in hosts_ok], PROBE_TIMEOUT)
        ranked = [(item["speed"], name) for name, item in meters.items() if item["speed"] > 0]
        ranked.sort(reverse=True)
        for speed, name in ranked:
            say("  %-38s %.2f MB/s" % (name, speed / 1048576))
        for name in hosts_ok:
            if name not in [item[1] for item in ranked]:
                say("  %-38s 没出数，保留备用" % name)
        known = [name for _, name in ranked]
        hosts_ok = known + [name for name in hosts_ok if name not in known]
        if ranked:
            base = ranked[0][0]
            width = pick_width(base)
            say("  最快 %s 单流 %.2f MB/s，初选 %d 并发" % (
                hosts_ok[0].replace("https://", ""), base / 1048576, width))
            if probe["size"] >= width * RACE_BYTES:
                ranges = [(index * RACE_BYTES, index * RACE_BYTES + RACE_BYTES - 1)
                          for index in range(width)]
                speed = race_workers("%s/%s" % (hosts_ok[0], tail), ranges, limit=1.5)
                if speed > 0:
                    say("  %d 并发 %.2f MB/s" % (width, speed / 1048576))
                    if base > 0 and speed < base * 0.8:
                        width = max(4, width // 2)
                        say("  并发反而更慢，降到 %d" % width)
                else:
                    say("  并发样本没回来（线路在抖），按 %d 并发直接开跑" % width)
            else:
                say("  样本太小，跳过并发测试")
        else:
            width = 8
            say("  测速没出数（线路在抖），先按 8 并发开跑，源全部保留")
        say("  选路用时 %.1f 秒" % (time.time() - began))
    wide = max(1, min(MAX_WORKERS, width))
    SEM = threading.Semaphore(wide)
    say("")
    say("启用策略：%d 并发，%d 个源%s" % (
        wide, len(hosts_ok), "（分片轮流取）" if len(hosts_ok) > 1 else ""))
    COUNTER["start"] = time.time()

    need.sort(key=lambda x: x["size"])
    prepare_track(need)
    INTERACTIVE = sys.stdout.isatty() and not args.pipe
    if INTERACTIVE:
        ansi_on()
    show_pending(need)
    bad, total = preflight(need, hosts_ok)
    if bad:
        say("预检：抽查 %d 个对象，%d 个现在取不到" % (total, len(bad)))
        for entry in bad[:3]:
            say("  %s" % entry["path"])
        if len(bad) * 2 >= total:
            say("  服务端这阵子多半在发布或抖，建议过几分钟再跑；现在也能硬跑，失败的会自动补下。")
        else:
            say("  少数对象暂时取不到，先跑，失败的会自动补下。")
    else:
        say("预检：抽查 %d 个对象，全部可取" % total)
    stop = threading.Event()
    spinner = start_progress(stop) if INTERACTIVE else None
    tmpdir = tempfile.mkdtemp(prefix="asr-stage-")
    failed = []
    failed_items = []
    with ThreadPoolExecutor(max_workers=wide) as pool_exec:
        futures = {pool_exec.submit(worker, zstd, staging, tmpdir, item, hosts_ok, wide): item
                   for item in need}
        for future in as_completed(futures):
            if future.result() == "fail":
                failed_items.append(futures[future])
    if failed_items:
        if not INTERACTIVE:
            say("")
            say("%d 个文件第一轮没下来，改成单流逐个补下（最多 5 分钟）" % len(failed_items))
        left = retry_failed(zstd, staging, tmpdir, failed_items, hosts_ok)
        failed = [item["path"] for item in left]
    stop.set()
    if spinner:
        spinner.join(timeout=1.0)
        clear_progress()

    elapsed = time.time() - COUNTER["start"]
    say("")
    say("完成 %d/%d 个，用时 %.1f 分钟，平均 %.2f MB/s" % (
        COUNTER["files"], COUNTER["len"], elapsed / 60,
        COUNTER["bytes"] / 1048576 / max(elapsed, 1)))
    with TRACK["lock"]:
        shaky = [(host.replace("https://", "").replace("/update", ""), cell)
                 for host, cell in HOST_HEALTH.items() if cell["bad"]]
    if shaky:
        say("源状态：" + " · ".join(
            "%s 成功 %d / 失败 %d" % (name, cell["ok"], cell["bad"])
            for name, cell in sorted(shaky, key=lambda pair: -pair[1]["bad"])))
    if failed:
        say("失败 %d 个（第一轮并发失败的文件已用单流逐个补过，仍未成功）：" % len(failed))
        for path in failed[:8]:
            say("  %s" % path)
        if len(failed) > 8:
            say("  ... 还有 %d 个" % (len(failed) - 8))
        with TRACK["lock"]:
            tally = {}
            for item in TRACK["items"].values():
                if item["state"] == "fail":
                    key = (item.get("error") or "未知原因").strip()
                    tally[key] = tally.get(key, 0) + 1
        for text, count in sorted(tally.items(), key=lambda pair: -pair[1])[:3]:
            say("  原因 %d 个：%s" % (count, text))
        say("过一会儿重跑一次即可接着补，已完成的不会重下。")
    shutil.rmtree(tmpdir, ignore_errors=True)
    return done(game, args, len(failed))


def fatal(text):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    paths = []
    try:
        base = os.path.dirname(os.path.abspath(sys.argv[0] if getattr(sys, "frozen", False) else __file__))
        paths.append(os.path.join(base, "错误日志.txt"))
    except Exception:
        pass
    paths.append(os.path.join(tempfile.gettempdir(), "ASR更新加速器-错误日志.txt"))
    body = "[%s] v%s\n%s\n" % (stamp, VERSION, text)
    for path in paths:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(body)
            wrote = path
            break
        except Exception:
            wrote = None
    say("")
    say("出错了，详细信息已写入：%s" % (wrote or "（写入失败）"))
    say(text.strip().splitlines()[-1] if text.strip() else "未知错误")
    say("")
    say("下一步建议：")
    say("  1. 把 错误日志.txt 发给作者，能直接定位")
    say("  2. 先照旧用 AzerothSurvivorsLauncher.exe 更新，不影响游戏")
    say("  3. 重跑一次有时就能过（网络或杀软偶发拦截）")
    if INTERACTIVE:
        try:
            input("按回车关闭 ...")
        except Exception:
            pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("")
        say("已中断，已下好的部分保留在 staging 里。")
        sys.exit(130)
    except SystemExit:
        raise
    except BaseException:
        import traceback
        fatal(traceback.format_exc())
        sys.exit(1)


















