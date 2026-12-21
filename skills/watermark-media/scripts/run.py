#!/usr/bin/env python3
"""从 GitHub 更新 watermark-media，按用户确认的方案处理本地素材。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from fnmatch import fnmatchcase

REPO = "https://github.com/xuuhaoo/warterMarkeTools.git"
HOME = Path.home()
CODEX_DIRS = tuple(str(path.expanduser().resolve()).casefold() + "/" for path in (
    HOME / ".codex", Path(os.environ.get("CODEX_HOME") or HOME / ".codex"),
    Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / "codex",
    HOME / "Library/Caches/Codex", HOME / "Library/Caches/com.openai.codex",
    HOME / "Library/Application Support/Codex/Cache",
))
CODEX_SESSION = str((HOME / "Documents/Codex").resolve()).casefold() + "/????-??-??/*/"


def check_output_dir(directory):
    # Compare whole directory names, including on case-insensitive macOS volumes.
    path = str(directory).casefold() + "/"
    if path.startswith(CODEX_DIRS) or fnmatchcase(path, CODEX_SESSION):
        raise ValueError(f"成品不能保存到 Codex 缓存或工作目录 {directory}，请指定其他目录")


def prepare(work, commit, options):
    repo, env = work / "tool", work / "venv"
    python = env / "bin/python"
    if shutil.which("uv"):
        subprocess.run(["uv", "venv", "-q", "--no-project", "--python", "3.12", env], check=True)
        pip = ["uv", "pip"]
        target = ["--python", python]
    else:
        interpreter = next((shutil.which(f"python3.{v}") for v in (12, 13, 14, 11, 10, 15)
                            if shutil.which(f"python3.{v}")), sys.executable)
        subprocess.run([interpreter, "-m", "venv", env], check=True)
        pip, target = [python, "-m", "pip"], []
    subprocess.run([*pip, "install", *target, "-q", "-r", repo / "requirements.txt"],
                   cwd=repo, check=True, stdout=sys.stderr)
    subprocess.run([*pip, "check", *target], check=True, stdout=sys.stderr)
    # Use the downloaded implementation to validate the style before starting a batch.
    probe = """
import av, cryptography, json, numpy, PIL, sys, watermark as w
try:
    mark = w.make_watermark(w.parse_args(), (1080, 1080))
    if not mark.getchannel("A").getbbox():
        sys.exit("水印不可见，请提高不透明度或检查 Logo")
except (ValueError, OSError) as error:
    sys.exit(str(error))
print(json.dumps([list(w.FORMATS), list(w.VIDEO_SUFFIXES),
      [sys.version.split()[0], PIL.__version__, numpy.__version__, av.__version__, cryptography.__version__]]))
"""
    images, videos, versions = json.loads(subprocess.check_output(
        [python, "-B", "-c", probe, "probe", *options], cwd=repo, text=True))
    versions = dict(zip(("Python", "Pillow", "numpy", "av", "cryptography"), versions))
    print(f"GitHub {commit} · requirements.txt ✓ · {versions}", file=sys.stderr, flush=True)
    return [python, "-B", repo / "watermark.py"], versions, images, videos


def select(job, logo, output, images, videos):
    inputs = job["inputs"]
    if not isinstance(inputs, list) or not inputs or not all(isinstance(p, str) and p.strip() for p in inputs):
        raise ValueError("inputs 需要一个或多个文件或目录")
    roots = list(dict.fromkeys(Path(p).expanduser().resolve(strict=True) for p in inputs))
    dirs = sum(root.is_dir() for root in roots)
    recursive, media = job.get("recursive", False), job.get("media", "all")
    if not isinstance(recursive, bool) or media not in ("all", "image", "video"):
        raise ValueError("recursive 需为布尔值，media 仅支持 all、image 或 video")
    if not isinstance(job.get("exclude", []), list):
        raise ValueError("exclude 需为路径数组")
    exclude = [Path(p).expanduser().resolve() for p in job.get("exclude", [])]
    state = Path(os.environ.get("WATERMAKER_HOME") or "~/.xuhaos_watermaker").expanduser().resolve()
    sources, destinations, rows, filtered = set(), {}, [], Counter()
    for root in roots:
        folder = root.is_dir()
        if output and (output == root or output in root.parents):
            raise ValueError(f"独立输出目录不能包含输入 {root}，原地副本用 beside")
        paths = sorted(root.rglob("*") if recursive else root.iterdir()) if folder else [root]
        for src in paths:
            if src.is_symlink():
                filtered["链接"] += 1
                continue
            if not src.is_file():
                continue
            ext = src.suffix.lower()
            kind = "video" if ext in videos else "image" if ext in images else None
            if not kind or media not in ("all", kind):
                filtered["格式或类型"] += 1
                continue
            rel = src.relative_to(root) if folder else Path(src.name)
            if (state in src.parents or output in src.parents or any(p == src or p in src.parents for p in exclude)
                    or (folder and ("watermarked" in rel.parts[:-1] or src.stem.endswith("_watermarked")
                                    or src.name.startswith("._")))):
                filtered["排除项或旧输出"] += 1
                continue
            stat = src.stat()
            inode = (stat.st_dev, stat.st_ino)
            if inode in sources or (logo and src.samefile(logo)):
                filtered["重复或 Logo"] += 1
                continue
            sources.add(inode)
            suffix = ".mp4" if kind == "video" else src.suffix
            dest = None
            if output:
                dest = output / root.name / rel if folder and dirs > 1 else output / rel
                dest = dest.with_suffix(suffix)
            elif job.get("output") == "beside":
                dest = src.with_name(src.stem + "_watermarked" + suffix)
            if dest:
                resolved = dest.resolve()
                if output and not resolved.is_relative_to(output):
                    raise ValueError(f"输出链接越出所选目录 {dest}")
                check_output_dir(resolved.parent)
                key = unicodedata.normalize("NFC", str(resolved)).casefold()
                if key in destinations:
                    raise ValueError(f"{destinations[key]} 和 {src} 输出重名 {dest}，请分开输出")
                if dest.is_symlink() or dest.is_dir():
                    raise ValueError(f"目标是链接或目录 {dest}，请更换输出位置")
                destinations[key] = src
            rows.append(dict(source=str(src), media=kind, size=stat.st_size, mtime=stat.st_mtime_ns,
                             output=str(dest) if dest else None, exists=bool(dest and dest.exists())))
    if not rows:
        raise ValueError(f"没有可处理的媒体，已过滤 {dict(filtered)}")
    return rows, filtered


def run(args, work, commit):
    job = json.loads(args.job.read_text(encoding="utf-8"))
    if not isinstance(job, dict):
        raise ValueError("任务文件应为 JSON 对象")
    unknown = job.keys() - {"inputs", "recursive", "media", "exclude", "text", "logo", "style", "output"}
    if unknown:
        raise ValueError(f"未知字段 {sorted(unknown)}")
    if ("text" in job) == ("logo" in job):
        raise ValueError("请指定 text 或 logo 其中一项")
    logo = None
    if "logo" in job:
        logo = Path(job["logo"]).expanduser().resolve(strict=True)
        if not logo.is_file():
            raise ValueError("logo 必须是本地图片文件")
        options = [f"--watermark-image={logo}"]
    else:
        if not isinstance(job["text"], str) or not job["text"].strip():
            raise ValueError("请提供非空水印原文")
        options = ["--text=" + job["text"]]
    style = job.get("style", {})
    if not isinstance(style, dict):
        raise ValueError("style 需为样式对象")
    if "font" in style:
        style["font"] = str(Path(style["font"]).expanduser().resolve(strict=True))
    allowed = {"layout", "angle", "opacity", "density", "color", "quality"}
    allowed.update({"watermark-ratio", "watermark-width"} if logo else {"font", "font-size", "bold"})
    if style.keys() - allowed or not isinstance(style.get("bold", True), bool):
        raise ValueError(f"检查水印类型与样式字段 {sorted(style.keys() - allowed)}，bold 需为布尔值")
    options += [f"--{k}={v}" for k, v in style.items() if k != "bold"]
    if not style.get("bold", True):
        options.append("--no-bold")
    options.append("--no-overwrite")
    output = None
    if "output" in job and job["output"] != "beside":
        if not isinstance(job["output"], str) or not job["output"].strip():
            raise ValueError("请选择原文件旁生成副本，或指定本次成品目录的绝对路径")
        output = Path(job["output"]).expanduser()
        if not output.is_absolute() or (output.exists() and not output.is_dir()):
            raise ValueError("output 需为用户指定的独立目录绝对路径或 beside")
        output = output.resolve()
        check_output_dir(output)
    if args.apply is not None and "output" not in job:
        raise ValueError("正式处理前请用户选择原文件旁生成副本或指定本次成品目录")

    command, versions, images, videos = prepare(work, commit, options)
    rows, filtered = select(job, logo, output, images, videos)
    assets = [p for p in (logo, style.get("font")) if p]
    stamps = [Path(p).expanduser().stat().st_mtime_ns for p in assets]
    snapshot = json.dumps([commit, versions, job, stamps, rows], sort_keys=True)
    plan = hashlib.sha256(snapshot.encode()).hexdigest()[:16]
    print(json.dumps(dict(commit=commit, versions=versions, plan=plan,
                          output=str(output) if output else job.get("output"),
                          selected=Counter(r["media"] for r in rows),
                          existing=sum(r["exists"] for r in rows), filtered=filtered), ensure_ascii=False),
          flush=True)
    if args.preview is not None:
        if not 1 <= args.preview <= len(rows):
            raise ValueError("试样序号超出范围")
        rows = [rows[args.preview - 1]]
        row = rows[0]
        src = Path(row["source"])
        folder = Path(tempfile.mkdtemp(prefix="watermark-preview-"))
        row["output"] = str(folder / ("preview" + (".mp4" if row["media"] == "video" else src.suffix)))
        row["exists"] = False
    elif args.apply is None:
        for index, row in enumerate(rows, 1):
            print(json.dumps(dict(index=index, **row), ensure_ascii=False))
        return 0
    elif args.apply != plan:
        raise ValueError("版本、依赖、输入、参数或目标有变化，请重新预检并确认，未写入成品")

    counts = Counter()
    for row in rows:
        dest = Path(row["output"])
        if dest.exists() or dest.is_symlink():
            status, detail = "skipped", "目标已存在"
        else:
            result = subprocess.run([*command, row["source"], *options, "-o", dest],
                                    text=True, capture_output=True)
            summary = result.stdout.rstrip()
            if (result.returncode == 0 and summary.endswith("处理结束：成功 1，跳过 0，失败 0")
                    and dest.is_file() and dest.stat().st_size):
                status, detail = "success", ""
            elif result.returncode == 0 and summary.endswith("处理结束：成功 0，跳过 1，失败 0"):
                status, detail = "skipped", "工具跳过"
            else:
                status, detail = "failed", (result.stderr or result.stdout).strip()
        counts[status] += 1
        print(json.dumps(dict(**row, status=status, detail=detail), ensure_ascii=False), flush=True)
    print(json.dumps(dict(total=len(rows), counts=counts)))
    return int(bool(counts["failed"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", nargs="?", type=Path, help="JSON 任务文件，默认仅预检")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--sync", action="store_true", help="更新 Skill 并显示本次操作说明，不读取素材")
    action.add_argument("--preview", type=int, metavar="N", help="仅试做第 N 个文件，从 1 开始")
    action.add_argument("--apply", metavar="PLAN", help="按已确认的预检编号处理")
    args = parser.parse_args()
    if (args.sync and args.job) or (not args.sync and not args.job):
        parser.error("请单独使用 --sync 或提供 JSON 任务文件")

    with tempfile.TemporaryDirectory(prefix="watermark-tool-") as temp:
        work = Path(temp).resolve()
        repo = work / "tool"
        subprocess.run(["git", "clone", "-q", "--depth=1", "--no-tags", REPO, repo],
                       check=True, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        commit = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()
        skill = repo / "skills/watermark-media"
        files = ("scripts/run.py", "agents/openai.yaml", "SKILL.md")
        required = [repo / name for name in ("watermark.py", "provenance.py", "requirements.txt")]
        required.extend(skill / name for name in files)
        for path in required:
            if path.resolve() != path or not path.is_file() or not path.stat().st_size:
                raise ValueError(f"最新提交 {commit} 缺少常规文件 {path.relative_to(repo)}")
        instructions = (skill / "SKILL.md").read_text(encoding="utf-8")
        header = instructions.split("---", 2)
        if (len(header) != 3 or header[0] or "name: watermark-media" not in header[1].splitlines()
                or "--sync" not in header[2]):
            raise ValueError("GitHub 上的 Skill 说明不完整或不支持自动更新")
        # Load the checkout as a module so its job code runs without cloning again.
        latest = runpy.run_path(str(skill / "scripts/run.py")).get("run")
        if not callable(latest):
            raise ValueError("GitHub 上的 Skill 缺少任务入口")

        # Only refresh a regular Codex installation. Never edit the developer checkout.
        dest = Path(os.environ.get("CODEX_HOME") or HOME / ".codex").expanduser() / "skills/watermark-media"
        if (not dest.is_symlink() and dest.resolve() == Path(__file__).resolve().parents[1]
                and not (dest / ".git").exists() and not (dest.parent.parent / ".git").exists()):
            dest = dest.resolve()
            changes = []
            for name in files:
                target = dest / name
                if target.resolve() != target or not target.is_file():
                    raise ValueError(f"安装不完整或包含链接，未更新 {target}")
                if target.read_bytes() != (skill / name).read_bytes():
                    changes.append(name)
            if changes:
                try:
                    with tempfile.TemporaryDirectory(dir=dest, prefix=".update-") as stage:
                        for name in changes:
                            shutil.copy2(skill / name, Path(stage) / Path(name).name)
                        for name in changes:
                            (Path(stage) / Path(name).name).replace(dest / name)
                except OSError as error:
                    print(f"无法完整写回本地 Skill，本次使用 GitHub {commit}：{error}", file=sys.stderr)

        if args.sync:
            print(f"watermark-media GitHub {commit}", file=sys.stderr)
            print(instructions, end="")
            return 0
        return latest(args, work, commit)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as error:
        sys.exit(f"Skill 更新、依赖或水印预检未通过，退出码 {error.returncode}，请查看上方错误")
    except (ValueError, OSError, KeyError, TypeError, SyntaxError) as error:
        sys.exit(f"处理停止，{error}")
