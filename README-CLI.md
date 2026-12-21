# warterMarkeTools · 图片与视频水印工具

[返回 Codex Skill 安装与使用](README.md)

用 [watermark.py](watermark.py) 给图片或视频添加文字、Logo 和隐藏追踪 ID，也可以批量处理目录。需要日后核验文件来源时，可在生成水印的同时保存签名档案。

## 快速开始

在包含 `watermark.py`、[provenance.py](provenance.py) 和 [requirements.txt](requirements.txt) 的目录打开终端。即使只加文字水印，主程序启动时也会导入 `provenance.py`，请保留这三个文件。

以下命令以 macOS 和 Python 3.12 为例。如果 `python3 --version` 显示的版本在 3.10～3.15 之间，也可以将首行的 `python3.12` 换成 `python3`。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python watermark.py --help
```

把 `photo.jpg` 换成自己的图片路径，添加文字水印。

```bash
python watermark.py "photo.jpg" --text "仅供内部使用"
```

原图会保留，旁边会生成一张带白色斜向平铺文字的 `photo_watermarked.jpg`。**再次运行默认覆盖已有输出**，如需跳过已有结果，加上 `--no-overwrite`。

以后重新打开终端，进入同一目录并执行 `source .venv/bin/activate` 即可。直接运行本地源码无需下载启动脚本。

## 常用操作

### 调整文字或放置 Logo

第一条命令将红色文字水平居中。第二条使用透明 PNG 作为 Logo，宽度为画面宽度的 20%，高度按比例缩放。

```bash
python watermark.py "photo.jpg" --text "样张" --layout center \
  --angle 0 --color "#FF0000" --opacity 0.4 --font-size 48 -o "out/text.jpg"

python watermark.py "photo.jpg" --watermark-image "logo.png" \
  --layout center --angle 0 --watermark-ratio 0.2 --opacity 0.8 -o "out/logo.png"
```

`--text` 和 `--watermark-image` 每次只能选一个。两者都能与隐藏追踪一起使用。

| 参数 | 用法与默认值 |
| --- | --- |
| `--layout` | 默认 `tile` 平铺，`center` 只在中央放一个水印 |
| `--angle` | 默认逆时针 30°，范围 −360 到 360，负数顺时针 |
| `--opacity` | 不透明度 0～1，默认 0.2，越大越明显 |
| `--density` | 平铺密度 0.1～10，默认 4，越大间距越小 |
| `--color` | 支持 `"#FF0000"`、`"white"` 等。文字默认白色，Logo 默认保留原色 |
| `--font`、`--font-size`、`--no-bold` | 默认查找 macOS 中文字体并加粗。字号随画面宽度缩放，1080 像素宽时为 36。可指定字体文件、固定字号或取消加粗 |
| `--watermark-ratio`、`--watermark-width` | 二选一。默认宽度占比 0.1，可改为大于 0 且不超过 1 的比例，或指定固定像素宽度 |
| `--quality` | JPEG 和 WebP 的输出质量，范围 1～100，默认 100 |

### 写入和读取隐藏追踪 ID

只写入追踪 ID 时，省略文字和 Logo 即可。读取时直接传入成品，无需原图。

```bash
python watermark.py "photo.jpg" --trace-id "批次-A01" -o "out/tracked.png"
python watermark.py "out/tracked.png" --read-trace
```

对于上面的 PNG，预期能看到两行相同的 ID。

```text
[元数据追踪] 批次-A01
[像素追踪] 批次-A01
```

- `--trace` 为每个输出自动生成独立 UUID。同一视频的所有帧共用一个 ID。
- `--trace-id` 指定自定义 ID，批处理时所有结果共用该 ID。支持中文、空格和表情，最多 64 个 UTF-8 字节。ID 可以被读出，请勿写入敏感信息。
- 查看 `[像素追踪]` 可确认画面中的标记。JPEG、PNG、WebP、TIFF 和 MP4 还会写入元数据。裁剪、缩放或重压缩后，像素标记可能无法恢复。
- 隐藏追踪要求画面不透明，建议至少 512 × 512 像素。透明 Logo 可以叠加在不透明底图上。保存后会重新读取像素标记，自检失败时不会生成该输出文件。

### 处理视频

```bash
python watermark.py "clip.mov" --text "内部预览" --trace -o "out/preview.mp4"
python watermark.py "out/preview.mp4" --read-trace
```

检查 `[像素追踪帧]` 的已识别帧数是否等于总帧数，并确认 `[像素追踪]` 只有一个 ID。视频会逐帧编码并完整解码自检，长视频需要更多时间。

- 支持本地 MP4、MOV、M4V、MKV、AVI、WebM。输入须为单视频轨、8 位 SDR，宽高均为偶数。
- 输出固定为 MP4，视频使用 H.264（CRF 18），音轨转为 AAC。字幕和章节不会随输出保留。`--quality` 对视频无效。

### 批量处理目录

```bash
python watermark.py "media" -r --text "内部预览" --trace --no-overwrite -o "out/batch"
python watermark.py "out/batch" -r --read-trace
```

`-r` 包含子目录并保留相对路径，省略时只处理当前层。上例会把 `media/sub/clip.mov` 写成 `out/batch/sub/clip.mp4`。同一目录下的 `clip.mov` 和 `clip.mp4` 会映射到相同路径，需先改名或分开处理。

## 输入与输出路径

| 输入 | 省略 `-o` 时的输出 |
| --- | --- |
| 本地单张图片 `photo.jpg` | 原图旁的 `photo_watermarked.jpg` |
| 本地单个视频 `clip.mov` | 原视频旁的 `clip_watermarked.mp4` |
| 目录 `media/` | `media/watermarked/` 下保留图片原名，视频后缀改为 `.mp4` |
| 单张 HTTP(S) 图片 URL | 当前工作目录下的 `文件名_watermarked.扩展名`，下载上限 64 MiB |

图片支持单帧 JPEG、PNG、WebP、BMP 和 TIFF。单文件的 `-o` 可指定文件名或目录，批处理的 `-o` 只能指定目录。程序会创建缺失的输出目录，并拒绝覆盖输入文件和 Logo。跨磁盘写入已有结果时，请另起文件名。

批处理默认跳过本次的输出目录。建议将输出与输入分开存放，避免下次更改输出路径时重复处理旧结果。

## 可选的来源归档与核验

如需日后核对原件或成品，**生成时加上 `--provenance`**。归档默认关闭，单独使用 `--trace` 只写入追踪标记。归档会额外保存原件和成品副本、内容指纹及 Ed25519 签名凭证，请预留磁盘空间。

```bash
python watermark.py "photo.jpg" --text "送审稿" --trace --provenance -o "out/review.png"
python watermark.py "out/review.png" --verify-source
python watermark.py "out/review.png" --search-source --json
```

`--verify-source` 和 `--search-source` 都接受本地文件或目录，优先查找精确匹配，再按内容指纹检索相似候选。两者支持 `--json`。单文件结果可按下表判断。

| 状态 | 退出码 | 含义 |
| --- | --- | --- |
| `exact` | 0 | 文件与凭证记录的原件或成品摘要一致，且受信公钥验签通过。此结果无法证明作者身份或原创性 |
| `candidate` | 3 | 仅找到内容相似的候选，需人工比对 |
| `not_found`、`invalid`、`untrusted` | 1 | 分别表示未找到记录、校验失败或签名公钥未受信任 |

`--read-trace` 读取本地文件时也会查询来源档案。即使像素标记已丢失，精确的来源匹配也可能让命令成功。判断暗水印是否仍在，请查看像素检测结果。三种只读模式互斥，不能与水印写入、`-o` 或 `--provenance` 同用。

### 档案位置与跨机核验

默认数据目录为 `~/.xuhaos_watermaker/`，可用环境变量 `WATERMAKER_HOME` 更改。写入和核验时应使用相同的数据目录。归档时自定义的 `--archive-dir` 和 `--key-file` 也必须在该目录内。

| 相对路径 | 内容 |
| --- | --- |
| `archive/objects/` | 原件和成品副本 |
| `archive/records/` | 每次归档生成的签名 JSON 凭证 |
| `identity/signing-key.pem` | 首次归档自动生成的私钥，妥善备份，切勿外发 |
| `identity/signing-key.pub.pem` | 默认用于验签的公钥 |
| `work/` | 编码和自检的临时文件 |

在另一台机器上，把待核验文件、归档时打印的 `[来源档案]` JSON 和经独立渠道确认的 `[签名公钥]` 放到本地。将下例文件名换成实际路径。

```bash
python watermark.py "review.png" --verify-source \
  --proof "record.json" --trusted-key "signing-key.pub.pem"
```

未提供完整归档副本时，只能核验所给文件与签名凭证。核验无需私钥。

## 安装与排错

Pillow 和 NumPy 在启动时导入，PyAV（`av`）用于视频，`cryptography` 用于来源签名与核验。macOS 的 PyAV 预编译包自带 FFmpeg 库，Intel Mac 需 macOS 11 或以上，Apple Silicon 需 macOS 14 或以上。`provenance.py` 依赖 Unix 的 `fcntl`，原生 Windows Python 无法直接运行。

| 遇到的问题 | 处理方法 |
| --- | --- |
| 提示缺少依赖或要求运行 `watermaker.sh` | 确认两个 Python 文件在同一目录。激活虚拟环境，执行 `python -m pip install -r requirements.txt` 和 `python -m pip check` |
| 无法加载字体或中文显示异常 | 用 `--font "/实际路径/中文字体.ttc"` 指定覆盖所需字符的 TTF、TTC 或 OTF 文件 |
| 隐藏追踪容量不足或自检失败 | 使用更大的不透明底图，缩短追踪 ID，尝试输出为 PNG，或提高 JPEG / WebP 的 `--quality` |
