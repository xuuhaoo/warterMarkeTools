# watermark-media · Codex 图片与视频水印 Skill

## 安装

把下面这段话发给 Codex。安装一次后，当前用户在各个项目中都能调用。**每次调用都会从 GitHub 默认分支更新 Skill 和水印工具**，无需手动拉取。

```text
请帮我安装 Codex Skill watermark-media。
如果当前仓库有 skills/watermark-media，请按本地 README 安装。
否则请按 https://github.com/xuuhaoo/warterMarkeTools 的 README 从 GitHub 安装。
验证安装结果后告诉我如何调用，先不要处理素材。
```

**运行环境**　需要联网、Git 和 Python 3.9+。推荐在 macOS 上使用 `uv`，Skill 会用它创建 Python 3.12 临时环境。没有 `uv` 时，请准备 Python 3.10～3.15 和对应的 venv、pip。

## 旧版升级

旧版没有自动更新入口。已安装旧版的用户只需把下面这段话发给 Codex 一次。

```text
请读取 https://github.com/xuuhaoo/warterMarkeTools 的最新 README，
按“旧版升级”将已安装的 watermark-media 升级到自动更新版。
先备份旧版，再验证自动更新，告诉我备份位置和 GitHub 提交号。不要处理素材。
```

<details>
<summary>给 Codex 的安装、旧版升级与验证步骤</summary>

本地安装时在仓库根目录运行，只有 GitHub 地址时在空目录运行。已支持自动更新的版本直接同步。普通旧版副本先备份，再从 GitHub 安装。若遇到其他同名 Skill、开发仓库或旧版软链接，保留原文件并说明情况，不强制覆盖。

```bash
(
  set -eu
  home="${CODEX_HOME:-$HOME/.codex}"
  skills="$home/skills"
  dest="$skills/watermark-media"
  repo="https://github.com/xuuhaoo/warterMarkeTools.git"
  if [ -e "$dest" ] || [ -L "$dest" ]; then
    if ! grep -Fq "$repo" "$dest/scripts/run.py" ||
       ! grep -qx 'name: watermark-media' "$dest/SKILL.md"; then
      echo "无法确认同名 Skill 来源，已保留 $dest" >&2
      exit 1
    fi
    if ! grep -q -- '--sync' "$dest/scripts/run.py"; then
      if [ -L "$dest" ] || [ -e "$dest/.git" ] || [ -e "$home/.git" ]; then
        echo "请在开发仓库更新旧版，已保留 $dest" >&2
        exit 1
      fi
      mkdir -p "$home/backups"
      backup="$(mktemp -d "$home/backups/watermark-media.XXXXXXXX")"
      tmp="$(mktemp -d)"
      trap 'rm -rf "$tmp"' EXIT
      git clone -q --depth 1 --no-tags "$repo" "$tmp/repo"
      src="$tmp/repo/skills/watermark-media"
      test -s "$src/SKILL.md"
      test -s "$src/agents/openai.yaml"
      python3 "$src/scripts/run.py" --help | grep -q -- '--sync'
      mv "$dest" "$backup/watermark-media"
      echo "旧版备份 $backup/watermark-media"
      if ! cp -R "$src" "$dest"; then
        if [ -e "$dest" ]; then mv "$dest" "$backup/incomplete"; fi
        mv "$backup/watermark-media" "$dest"
        exit 1
      fi
    fi
  elif [ -f skills/watermark-media/SKILL.md ]; then
    mkdir -p "$skills"
    cp -R skills/watermark-media "$dest"
  else
    python3 "$skills/.system/skill-installer/scripts/install-skill-from-github.py" \
      --repo xuuhaoo/warterMarkeTools --path skills/watermark-media
  fi
  test -s "$dest/SKILL.md"
  test -s "$dest/agents/openai.yaml"
  python3 "$dest/scripts/run.py" --help >/dev/null
  python3 "$dest/scripts/run.py" --sync >/dev/null
  echo "已验证 Skill 和自动更新 $dest"
)
```

若缺少内置安装器，执行 `git clone --depth 1 https://github.com/xuuhaoo/warterMarkeTools.git`，进入下载的仓库根目录，重新运行上面的命令。检查通过后报告安装路径、GitHub 提交号、备份位置（如有）和调用示例。验证不需要素材。

</details>

## 使用

安装后在下一轮对话中直接描述需求，也可以用 `$watermark-media` 指定这个 Skill。

**给单张图片加文字**

> 用 `$watermark-media` 给这张照片加“仅供内部预览”，白字斜向平铺，不透明度 20%。先做一张给我看。

**给多个文件夹里的图片和视频加 Logo**

> 给“活动现场”和“幕后花絮”两个文件夹里的照片和视频都加上我上传的 Logo，包含子目录。水平居中，宽度占画面的 15%，不透明度 60%。先试一个视频，等我确认。

**看完试样，继续调整或正式输出**

> 再淡一点，把不透明度改为 35%，用刚才的原片再试一次。

> 效果满意。在每个原文件旁生成副本。

> 效果满意。这次请保存到 `~/Pictures/活动成品`，保留子目录结构，处理前和我确认完整路径。

Codex 会补问缺少的路径、水印文字或 Logo。可以反复试做，也可以跳过试样。正式处理前有两种保存方式可选。

- **在原文件旁生成副本**，无需输入目录。
- **另存到其他目录**，每次由你提供保存路径。如果这次还没提供，Codex 会先询问，不会自动沿用上次的目录。

Codex 会列出实际保存位置、文件数量和参数供你确认。两种方式都保留原件、跳过已有成品，不会把成品写入 Codex 缓存或会话工作目录。如果原件位于这些目录，请另选保存路径。完成后会汇总成功、跳过、失败的数量及原因，并提供成品路径。

## 自动更新方式

每次调用先通过 `--sync` 获取本仓库默认分支的最新操作说明。普通安装会同步 `SKILL.md`、`agents/openai.yaml` 和 `scripts/run.py`，对这三个文件的本地修改会被更新覆盖。开发用的软链接和仓库源码保持原样，本次仍使用 GitHub 版本。若本地目录只读，会提示无法写回并使用本次下载的版本。

每次预检、试样和正式处理都从同一份新下载的提交运行 Skill 脚本和水印工具，按该版本安装并检查依赖。一次批处理共用同一版本。下载或校验失败时停止。预检后如果提交发生变化，需重新预检并确认。

[查看水印工具介绍、命令行用法和常见问题 →](README-CLI.md)
