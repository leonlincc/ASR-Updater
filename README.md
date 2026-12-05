# ASR 更新加速器

Azeroth Survivors Reborn（Azeroth Survivors）官方启动器的更新预下载加速工具。

官方启动器 `AzerothSurvivorsLauncher.exe` 更新时是**单文件、单连接顺序下载**，到 Cloudflare 的单流速度只有 0.3–0.9 MB/s，几个 GB 的更新要等很久。本工具把清单里缺的对象先下载好、解压好、按启动器约定的格式放进 `.azs\staging`，启动器启动时会直接采用，只做校验和安装。

## 原理

1. 读官方清单 `https://dl.azreborn.com/update/manifest.json`（四个源并行请求，最多 3 秒，带实时读数），并单独拉一份 pack 索引 `/update/packs.json`
2. 比对本地文件与清单，算出还缺哪些对象；内容相同的文件按哈希只下一次。pack 索引里默认启用、或已被 `WTF/Config.wtf` 的 cvar 打开的包也一并预下载
3. 探测所有下载源（`dl`、`dl1`、`dl2`、`dl3`），按实测速度排序，能用的全部保留，按速度轮流取
4. 四个源同时测单流，总窗口 2 秒；按档位定并发后再做 1.5 秒并发验证；单个对象按 Range 切成多段并行下载
5. zstd 解压并校验解压后大小与清单一致，再原子写入 `.azs\staging`

启动器除了 `manifest.json` 还有一套独立的 pack 体系（`hd` / `spellfx` / `hdcreatures` 等）。这些包不在 `manifest.files` 里，但对象同样位于 `objects/<hash>`、同样是 zstd 流、解压后 blake3 等于索引里的 hash，也落在同一个 `.azs\staging`。只读 manifest 会漏掉整个 pack 体系，启动器最后仍会单流慢慢补下。

全程只写 `.azs\staging` 和同盘的临时工作目录；只**读** `WTF/Config.wtf` 判断可选包开关，不写 `UserData`、`WTF`、`Interface`，也不改游戏本体文件。最终文件哈希与 pack 索引签名由启动器自己校验。

## 失败与重试

服务端会间歇性抽风（官方启动器自己的 `update-error.log` 里就有 `dl1`–`dl3` 返回 530、`dl` 返回 `unexpected end of file` 的记录），版本刚发布时对象也可能还没传完。本工具的对策：

- 开跑前抽查 12 个对象，取不到就先提示“服务端多半在发布或抖”，不用等几十个文件报错才发现
- 单个对象重试 6 次，退避带随机抖动；分片失败会自动回落到整文件单流
- 某条线路开始返回 530/429 时，正在下的分片自动切到健康源，跑完打印“源状态：成功 N / 失败 M”
- 第一轮并发失败的文件，收尾时改成单流逐个再补一遍（最多 5 分钟）
- 解压后再做一次 blake3 复核，和清单不一致就判失败重下，不会把坏包留在 staging
- 失败原因写进面板和日志（404 / 530 / 429 / 超时 / 网页冒充文件 / 解压不符 / 哈希不符），不再是一行空白
- pack 索引取不到时只跳过可选包，不影响 manifest 更新；启动器会自己补下

## 下载进度

下载时屏幕底部有一块实时刷新的区域：

```
待下载文件 5/17   总速度 6.42 MB/s   剩余 1.85G   预计 4:48
  Data/patch-1.MPQ                        100.0%   0.00 MB/s  53.5M/53.5M
  Data/patch-F.MPQ                         55.0%   0.80 MB/s  24.2M/44.1M
  amd_fidelityfx_framegeneration_vk.dll    62.0%   1.20 MB/s  21.8M/35.1M
在跑 3 个文件  ·  队列 12  ·  失败 0
```

- 首行：已完成/待下载总数、总速度、剩余大小、预计剩余时间
- 下载完、正在解压校验的文件也计入已完成，行尾显示“解压校验中”
- 每行一个文件：名称、百分比、该文件当前速度、已下/总大小；`[pack]` 开头的是 pack 索引里的可选包
- 在跑的最多显示 8 个（按剩余量排），校验中 3 个，最近完成的 3 个标 100%
- 下载顺序按体积从小到大，小文件先落地，计数几秒内就开始动
- 待下载清单：50 个以内全部打印；超过 50 个列最大的 20 个，完整清单写入 `待下载清单.txt`
- 通过管道或 `--pipe` 运行时自动退回逐条日志

## 下载
到 [Releases](https://github.com/leonlincc/ASR-Updater/releases/latest) 下载 `ASR-Updater-v1.3.0-win64.exe`（即 ASR更新加速器，Windows 64 位单文件），双击即可运行。

## 用法

1. 完全关闭 `AzerothSurvivorsLauncher.exe`
2. 双击 `ASR更新加速器.exe`
3. 等它跑完，按回车会自动打开启动器，点更新即可（通常几十秒装完）

跑完会打印完成数、用时、平均速度、失败原因，再给一段“下一步建议”，窗口不会自己关掉；按回车才会打开启动器，最后一次回车才关闭窗口。用 `--no-launch` 只看建议、不启动。

解码器内置在程序里（zstandard），单个 exe 直接运行，不再需要 zstd.exe。

## 参数

| 参数 | 说明 |
| --- | --- |
| `--game <路径>` | 指定游戏目录，默认自动从程序所在位置向上查找 |
| `--workers <N>` | 固定并发数，默认 0 表示按实测自动选择 |
| `--host <URL>` | 追加下载源，多个用逗号分隔 |
| `--dry-run` | 只统计缺口，不下载 |
| `--test` | 自检：取一个样本对象下载解压校验 |
| `--no-launch` | 跑完不打开启动器 |
| `--force` | 启动器开着也照常下载（会抢带宽，不建议） |
| `--pipe` | 非交互模式，不等待按键 |

## 环境

- Windows 10 / 11，无需安装 Python
- 需要能访问 `dl.azreborn.com`（走系统代理时自动生效，支持 `HTTP_PROXY` / `HTTPS_PROXY`）

## 落盘与诊断

- 临时工作目录在 `.azs\work`（和 `.azs\staging` 同盘），几百 MB 的解压文件不再写进 C: 系统临时目录；跑完自动清理
- 写入 staging 先同盘原子改名，遇到跨盘错误码改走「复制到目标盘 + 同目录改名」；任何情况都不删已经落地的文件
- 写入失败把 Windows 错误码翻成人话：`WinError 17` 跨盘、`32` 文件被占用、`112` 磁盘满、`5` 权限被拦
- 失败原因按线程隔离（原先是全局一个变量，多线程并发会把 A 文件的原因显示成 B 文件的）
- 每个文件的完整失败原因写进 `失败明细.txt`（时间 + 路径 + 原文，不截断）；`错误日志.txt` 只留程序自身崩溃的堆栈
- 进度面板按显示宽度排版（中文算 2 列），打印日志前先清面板，不会再出现进度块错位或报错被下一帧吞掉
- 单实例锁记录 PID + 进程名 + 版本，旧锁的 PID 被系统复用时不会误判

## 已知限制

- 本机实测长期只有 `dl.azreborn.com` 可用；`dl1`–`dl3` 会解析但常返回 530 或连接被重置，工具会跳过它们，等它们恢复后自动启用
- 速度上限取决于本地到 Cloudflare 的线路，实测 8–9 MB/s 已是并发上限附近
- 下载中断后重跑即可，已完成的文件不会重复下载
- 可选包（`hd` 约 804MB、`hdcreatures` 约 260MB 等）只在 `WTF/Config.wtf` 里对应 cvar 打开时才预下载；默认只处理索引里 `default_on` 的包
- pack 索引由启动器签名校验并单独维护，工具只读索引内容；最终装哪些包仍由启动器决定
- 分段请求 45 秒无数据就断开重来，避免一条半死连接把整个文件拖住

## 许可

MIT。这是非官方工具，只预下载官方已发布的更新内容，不分发游戏文件。

---

# ASR Updater (English)

A prefetch accelerator for the official launcher of Azeroth Survivors Reborn.

The official launcher downloads updates through a single connection, one file at a time, which is throttled to 0.3–0.9 MB/s per stream. This tool reads the official manifest, downloads the missing objects with multi-source probing, adaptive concurrency and ranged parallel chunks, decompresses them with zstd, verifies the decompressed size, and places them into `.azs\staging` where the launcher picks them up directly.

## How it works

1. Read `https://dl.azreborn.com/update/manifest.json` (four hosts probed in parallel, 3s max) plus the separate `/update/packs.json` pack index
2. Diff against local files to find missing objects; entries sharing a hash are fetched once. Packs that are `default_on` or enabled via a cvar in `WTF/Config.wtf` are prefetched too
3. Rank the working hosts by measured single-stream speed, keep all of them and rotate chunks across them
4. Race all hosts for 2s at once, pick the connection count by tier, confirm with a 1.5s concurrency check; large objects are split into ranged chunks
5. Decompress with zstd, verify size, atomically write into `.azs\staging`

The launcher maintains a separate pack index (`/update/packs.json`) for optional packs such as `hd`, `spellfx` and `hdcreatures`. Those packs are absent from `manifest.files`, but their objects live under the same `objects/<hash>` path, are zstd streams whose decompressed blake3 equals the indexed hash, and land in the same `.azs\staging`. Reading only the manifest leaves the whole pack system out, so the launcher ends up downloading them slowly on its own.

Only `.azs\staging` and a temporary directory on the same drive are written. `WTF/Config.wtf` is read (never written) to check optional-pack cvars; `UserData`, `WTF`, `Interface` and game files are not modified. Final hash and pack-index signature verification is left to the launcher.

## Failures and retries

The CDN is intermittently flaky — the official launcher's own `update-error.log` records `dl1`–`dl3` answering 530 and `dl` returning `unexpected end of file`. Right after a release, some objects may also not be uploaded yet. This tool handles that by:

- Sampling 12 objects before the run and warning early when the server is mid-release
- Retrying each object 6 times with jittered backoff; a failed ranged transfer falls back to a whole-file single stream
- Moving chunks off a host as soon as it starts answering 530/429, then printing `host status: ok N / fail M` at the end
- Re-downloading first-round failures serially, one at a time, for up to 5 minutes
- Verifying blake3 after decompression so a corrupt object never stays in staging
- Recording the real reason (404 / 530 / 429 / timeout / HTML instead of data / size mismatch / hash mismatch) in the panel and the log

## Writing and diagnostics

- Work directory lives in `.azs\work`, on the same volume as `.azs\staging`, so multi-hundred-MB decompressed files never land in the system temp drive; it is removed afterwards
- Staging writes try an atomic same-volume rename first, then fall back to copy-into-place when the OS reports a cross-volume move; an already-placed file is never deleted
- Windows error codes are translated (`WinError 17` cross-volume, `32` in use, `112` disk full, `5` access denied)
- Failure reasons are per-thread, so concurrent failures no longer report each other's cause
- Full failure text goes to `失败明细.txt` (timestamp, path, untruncated reason); `错误日志.txt` keeps crash tracebacks only
- The panel is laid out by display width (CJK counts as 2 cells) and cleared before any log line, so it no longer garbles or swallows messages
- Ranged requests abort after 45s without data so one half-dead connection cannot stall a whole file

## Progress display

A live block is redrawn at the bottom of the console while downloading:

```
待下载文件 5/17   总速度 6.42 MB/s   剩余 1.85G   预计 4:48
  Data/patch-1.MPQ                        100.0%   0.00 MB/s  53.5M/53.5M
  Data/patch-F.MPQ                         55.0%   0.80 MB/s  24.2M/44.1M
  amd_fidelityfx_framegeneration_vk.dll    62.0%   1.20 MB/s  21.8M/35.1M
在跑 3 个文件  ·  队列 12  ·  失败 0
```

The header shows completed/total files, aggregate speed, remaining size and ETA. Files that finished downloading and are still being decompressed count as completed and are marked `解压校验中`. Each row shows file name, percent, per-file speed and downloaded/total size. Up to 8 in-flight files, 3 verifying files and the 3 most recent completions are shown. Files are fetched smallest first, so the counter starts moving within seconds. The pending list is printed in full up to 50 files; beyond that the 20 largest are printed and the full list is written to `待下载清单.txt`. When output is piped or `--pipe` is used, plain log lines are printed instead.

## Download
Grab `ASR-Updater-v1.3.0-win64.exe` (ASR Updater, Windows x64, single file) from [Releases](https://github.com/leonlincc/ASR-Updater/releases/latest) and run it.

## Usage

1. Close `AzerothSurvivorsLauncher.exe`
2. Run `ASR更新加速器.exe`
3. When it finishes, press Enter to launch the launcher and start the update

When the download ends it prints the completed count, elapsed time, average speed and any failure reasons, followed by next-step suggestions. The window never closes on its own: Enter opens the launcher, and a final Enter closes the window. `--no-launch` prints the suggestions without starting anything.

The decoder (zstandard) is built in; no external zstd.exe is needed.

## Options

| Option | Description |
| --- | --- |
| `--game <path>` | Game directory, auto-detected by default |
| `--workers <N>` | Fixed concurrency, `0` means auto |
| `--host <URL>` | Extra download host(s), comma separated |
| `--dry-run` | Report the gap only, no download |
| `--test` | Self test: fetch one sample object and verify it |
| `--no-launch` | Do not open the launcher at the end |
| `--force` | Download even while the launcher is running |
| `--pipe` | Non-interactive mode |

## Notes

- On this machine only `dl.azreborn.com` has been usable; `dl1`–`dl3` resolve but often answer 530 or drop the connection, so they are skipped until they recover
- Throughput is bounded by the route to Cloudflare; 8–9 MB/s is close to the practical ceiling here
- Re-running after an interruption resumes without re-downloading completed objects
- Four retries with 2/4/8s backoff; a failed ranged download falls back to a single-stream fetch
- Optional packs (`hd` ~804 MB, `hdcreatures` ~260 MB, ...) are prefetched only when their cvar is enabled in `WTF/Config.wtf`; otherwise only `default_on` packs such as `spellfx` are handled. The pack index is signed and owned by the launcher; this tool only reads it

## License

MIT. Unofficial tool. It only prefetches official update content and redistributes no game files.






