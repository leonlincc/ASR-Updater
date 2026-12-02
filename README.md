# ASR 更新加速器

Azeroth Survivors Reborn（Azeroth Survivors）官方启动器的更新预下载加速工具。

官方启动器 `AzerothSurvivorsLauncher.exe` 更新时是**单文件、单连接顺序下载**，到 Cloudflare 的单流速度只有 0.3–0.9 MB/s，几个 GB 的更新要等很久。本工具把清单里缺的对象先下载好、解压好、按启动器约定的格式放进 `.azs\staging`，启动器启动时会直接采用，只做校验和安装。

## 原理

1. 读官方清单 `https://dl.azreborn.com/update/manifest.json`
2. 比对本地文件与清单，算出还缺哪些对象
3. 探测所有下载源（`dl`、`dl1`、`dl2`、`dl3`），按实测速度排序，能用的全部保留，按速度轮流取
4. 按当前网络实测结果自动选并发数；单个对象按 Range 切成多段并行下载
5. zstd 解压并校验解压后大小与清单一致，再原子写入 `.azs\staging`

全程只写 `.azs\staging`，不碰 `UserData`、`WTF`、`Interface`，也不改游戏本体文件。最终文件哈希由启动器自己校验。

## 下载
到 [Releases](https://github.com/leonlincc/ASR-Updater/releases/latest) 下载 `ASR更新加速器.exe`（Windows 64 位单文件），双击即可运行。

## 用法

1. 完全关闭 `AzerothSurvivorsLauncher.exe`
2. 双击 `ASR更新加速器.exe`
3. 等它跑完，按回车会自动打开启动器，点更新即可（通常几十秒装完）

单文件 exe 已内置 zstd，下载后直接双击运行，不需要额外文件。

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

## 已知限制

- 本机实测长期只有 `dl.azreborn.com` 可用；`dl1`–`dl3` 会解析但常返回 530 或连接被重置，工具会跳过它们，等它们恢复后自动启用
- 速度上限取决于本地到 Cloudflare 的线路，实测 8–9 MB/s 已是并发上限附近
- 下载中断后重跑即可，已完成的文件不会重复下载

## 许可

MIT。这是非官方工具，只预下载官方已发布的更新内容，不分发游戏文件。

---

# ASR Updater (English)

A prefetch accelerator for the official launcher of Azeroth Survivors Reborn.

The official launcher downloads updates through a single connection, one file at a time, which is throttled to 0.3–0.9 MB/s per stream. This tool reads the official manifest, downloads the missing objects with multi-source probing, adaptive concurrency and ranged parallel chunks, decompresses them with zstd, verifies the decompressed size, and places them into `.azs\staging` where the launcher picks them up directly.

## How it works

1. Read `https://dl.azreborn.com/update/manifest.json`
2. Diff against local files to find missing objects
3. Probe every download host (`dl`, `dl1`, `dl2`, `dl3`), rank by measured speed, keep all working hosts and rotate chunks across them
4. Tune the connection count from measured throughput; large objects are split into ranged chunks
5. Decompress with zstd, verify size, atomically write into `.azs\staging`

Only `.azs\staging` is written. `UserData`, `WTF`, `Interface` and game files are never touched. Final hash verification is left to the launcher.

## Download
Grab `ASR更新加速器.exe` (Windows x64, single file) from [Releases](https://github.com/leonlincc/ASR-Updater/releases/latest) and run it.

## Usage

1. Close `AzerothSurvivorsLauncher.exe`
2. Run `ASR更新加速器.exe`
3. When it finishes, press Enter to launch the launcher and start the update

The single-file executable bundles zstd; no extra files are needed.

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

## License

MIT. Unofficial tool. It only prefetches official update content and redistributes no game files.



