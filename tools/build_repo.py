#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 repository.mistuary：从各插件 GitHub Release 拉包，标准化后生成 Kodi 插件源。

用法：
    python tools/build_repo.py             # 在线：走 GitHub API 拉 Release
    python tools/build_repo.py --offline   # 离线：只读 cache/ 里预置的包

设计要点：
  - 配置全在 tools/plugins.json，加插件/改目标 Kodi 版本只改那里。
  - 各插件打包方式不同（Release zip / 源码 zip / 多架构），靠 mode 分流。
  - 无论上游 zip 顶层叫什么，统一重建成 <addon id>/ 并改名为 <id>-<version>.zip，
    因为 Kodi 按 addon.xml 的 version 拼下载路径。
  - 版本分流只按主版本号：kodi22 用 minversion=22.0.0，kodi21 用 maxversion=21.9999。
  - tag 支持 latest / latest-<后缀>：前者取上游 make_latest 的 Release，后者列出
    全部 Release 取 tag 以「-<后缀>」结尾且版本号最大的正式版（皮肤 Omega 用这个）。
    解析出的具体 tag 同时作为 cache key，避免 latest 命中旧缓存。
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import PurePosixPath, Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "tools" / "plugins.json"
CACHE_DIR = ROOT / "cache"
REPO_ADDON_DIR = ROOT / "repository.mistuary"

EXCLUDE_DIRS = {
    ".git", ".github", "__pycache__", ".workbuddy", ".workbuddy-ai",
    "tools", "docs", "build", "dist", ".vscode", ".idea",
}
EXCLUDE_GLOBS = ("*.pyc", "*.log", "*.bak", "*.orig", "*.rej", ".gitignore", ".gitattributes")


def log(msg: str) -> None:
    print(f"[repo] {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"[repo] WARN {msg}", file=sys.stderr, flush=True)


def load_config() -> dict:
    with CONFIG_PATH.open(encoding="utf-8") as fh:
        return json.load(fh)


def gh_api(path: str, token: str | None) -> dict:
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "mistuary-repo-builder/1.0"},
    )
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def download(url: str, dest: Path, token: str | None) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": "mistuary-repo-builder/1.0"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(req, timeout=180) as resp, dest.open("wb") as fh:
        shutil.copyfileobj(resp, fh)
    return dest


def pick(assets: list, *patterns: str) -> dict | None:
    for pattern in patterns:
        for asset in assets:
            if fnmatch.fnmatch(asset["name"], pattern):
                return asset
    return None


def version_tuple(tag: str) -> tuple[int, ...]:
    """从 tag 里抽出所有数字段作为版本键：v2.4.12-Omega -> (2, 4, 12)。"""
    nums = re.findall(r"\d+", tag)
    return tuple(int(n) for n in nums) if nums else (0,)


def resolve_latest(repo: str, tag: str, token: str | None) -> dict | None:
    """解析 latest / latest-<后缀> 为具体的 Release。

    - latest            -> 等同 /releases/latest（上游把 main 标为 make_latest）
    - latest-<suffix>   -> 列出全部 Release，取 tag 以 <suffix> 结尾且版本号最大的
      正式版；皮肤 Omega 就是这么发的（make_latest=false，不会进 /latest）。
    返回 None 表示没找到符合条件的 Release，调用方应跳过该变体。
    """
    if tag == "latest":
        return gh_api(f"/repos/{repo}/releases/latest", token)
    suffix = tag[len("latest-"):] if tag.startswith("latest-") else None
    if not suffix:
        warn(f"未知的动态 tag：{tag}")
        return None
    releases = gh_api(f"/repos/{repo}/releases?per_page=100", token)
    candidates = [
        r for r in releases
        if not r.get("draft")
        and not r.get("prerelease")
        and (r.get("tag_name") or "").endswith(suffix)
    ]
    if not candidates:
        warn(f"{repo} 没有以 {suffix} 结尾的正式版 Release")
        return None
    chosen = max(candidates, key=lambda r: version_tuple(r["tag_name"]))
    log(f"动态 tag {tag} -> {chosen['tag_name']}")
    return chosen


def stage(plugin_id: str, tag: str, index: int, assets: list | None, token: str | None,
          repo: str | None = None, resolved_tag: str | None = None) -> Path | None:
    """按逻辑序号把资产落到 cache/：0=主包，1=arm64 二进制，2=amd64 二进制。

    cache key 用解析后的具体 tag，不要用字面量 latest —— 否则上游发新版后
    在线构建仍会命中旧缓存，等于永远停在第一次下载的版本。
    """
    cache_tag = resolved_tag or tag
    dest = CACHE_DIR / f"{plugin_id}--{cache_tag}--{index}.zip"
    if dest.exists():
        log(f"cache 命中 {dest.name}")
        return dest
    if not assets or index >= len(assets):
        return None
    asset = assets[index]
    url = asset["browser_download_url"]
    if not url:
        # source 模式：自动源码 zip 不在 assets 里，走 codeload
        ref = resolved_tag or tag
        url = f"https://codeload.github.com/{repo}/zip/refs/tags/{ref}"
        log(f"下载源码 zip（codeload）{repo}@{ref}")
    else:
        log(f"下载 {asset['name']}")
    return download(url, dest, token)


def choose_assets(mode: str, repo: str, plugin_id: str, assets: list) -> list:
    """返回 [(逻辑序号, asset)]，顺序与 stage() 约定一致。"""
    if mode == "source":
        # GitHub 自动生成的源码 zip 不出现在 releases assets API 里，
        # 这里构造一个虚拟 asset，交给 stage() 走 codeload 下载。
        return [(0, {"name": f"{repo.split('/')[-1]}-source.zip", "browser_download_url": ""})]
    if mode == "faststrm_universal":
        result = []
        for index, patterns in (
            (0, ("service.faststrm-*-arm64.zip", "service.faststrm-*.zip")),
            (1, ("faststrm_linux_arm64",)),
            (2, ("faststrm_linux_amd64",)),
        ):
            asset = pick(assets, *patterns)
            if asset is None:
                warn(f"faststrm 缺少资产：{patterns}")
                return []
            result.append((index, asset))
        return result
    asset = pick(assets, f"{plugin_id}-*.zip")
    return [(0, asset)] if asset else []


def find_addon_dir(root: Path) -> Path:
    candidates = list(root.rglob("addon.xml"))
    if not candidates:
        raise ValueError(f"目录内没有 addon.xml：{root}")
    return min(candidates, key=lambda p: len(p.parts)).parent


def read_addon(src: Path) -> tuple[str, str]:
    root = ET.parse(src).getroot()
    return root.get("id"), root.get("version")


def clean_tree(src: Path, dst: Path) -> None:
    """复制插件内容到 dst，剔除开发文件；media/ 只留 Textures.xbt。"""
    for item in src.iterdir():
        if item.name in EXCLUDE_DIRS:
            continue
        if any(fnmatch.fnmatch(item.name, pattern) for pattern in EXCLUDE_GLOBS):
            continue
        if item.is_dir():
            target = dst / item.name
            target.mkdir(parents=True, exist_ok=True)
            if item.name == "media":
                xbt = item / "Textures.xbt"
                if xbt.exists():
                    shutil.copy2(xbt, target / "Textures.xbt")
                continue
            clean_tree(item, target)
        else:
            shutil.copy2(item, dst / item.name)


def extract_assets(addon_dir: Path, work: Path) -> dict[str, Path]:
    """按 addon.xml 的 <assets> 抽取图标，统一落到 work/icon.png、work/fanart.jpg。

    Kodi 源列表按 <assets> 里的相对路径拼到 <artdir>/<addon id>/ 下读取；
    仓库目录只放根目录 icon.png / fanart.jpg，因此还需要让 addons.xml 指向根目录。
    这里只负责抽出实际文件，索引路径改写由 normalize_index_assets() 完成。
    """
    result: dict[str, Path] = {}
    addon_xml = addon_dir / "addon.xml"
    tree = ET.parse(addon_xml)
    assets_node = tree.getroot().find("./extension[@point='xbmc.addon.metadata']/assets")
    if assets_node is None:
        return result
    for tag, target_name in (("icon", "icon.png"), ("fanart", "fanart.jpg")):
        node = assets_node.find(tag)
        if node is None or not node.text:
            continue
        relative = node.text.strip().replace("\\", "/").lstrip("/")
        source = addon_dir / relative
        if not source.is_file():
            warn(f"{addon_dir.name} 声明的 {tag} 不存在：{relative}")
            continue
        dest = work / target_name
        shutil.copy2(source, dest)
        result[tag] = dest
    return result


def normalize_index_assets(addon_xml: bytes, assets: dict[str, Path]) -> bytes:
    """只改 addons.xml 的 <assets> 路径，指向仓库里的根目录图标文件。

    插件包里的 addon.xml 保持原样；仓库列表已经把 resources/icon.png 等文件
    抽到 <datadir>/<addon id>/icon.png，所以索引必须同步改名，否则 Kodi 会
    去请求不存在的 <addon id>/resources/icon.png。
    """
    text = addon_xml.decode("utf-8")
    for tag, target in (("icon", "icon.png"), ("fanart", "fanart.jpg")):
        if tag not in assets:
            continue
        pattern = re.compile(rf"(<{tag}\s*>)\s*([^<]+?)\s*(</{tag}>)")

        def replace(match: re.Match[str]) -> str:
            value = match.group(2).strip().replace("\\", "/").lstrip("/")
            if PurePosixPath(value).name != target:
                return match.group(0)
            return f"{match.group(1)}{target}{match.group(3)}"

        text = pattern.sub(replace, text)
    return text.encode("utf-8")


def normalize(addon_src: Path, work: Path) -> tuple[Path, bytes, dict[str, Path]]:
    """把插件目录重建成 <id>/ 并打包成 <id>-<version>.zip，同时抽出图标。"""
    addon_id, version = read_addon(addon_src / "addon.xml")
    stage_root = work / "stage"
    stage_root.mkdir(parents=True, exist_ok=True)
    out_dir = stage_root / addon_id
    out_dir.mkdir(parents=True, exist_ok=True)
    clean_tree(addon_src, out_dir)

    zip_path = work / f"{addon_id}-{version}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(out_dir.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(stage_root).as_posix())
    assets = extract_assets(out_dir, work)
    addon_xml = (out_dir / "addon.xml").read_bytes()
    index_xml = normalize_index_assets(addon_xml, assets)
    if index_xml != addon_xml:
        log(f"{addon_id} 索引资源路径已指向根目录图标")
    log(f"标准化 {addon_id} {version} -> {zip_path.name}（图标 {len(assets)} 个）")
    return zip_path, index_xml, assets


def assemble_faststrm(kodi_zip: Path, arm_bin: Path, amd_bin: Path, work: Path) -> Path:
    """用 arm64 包做框架，塞入两种架构二进制，产出 universal 插件目录。"""
    unzip_dir = work / "framework"
    with zipfile.ZipFile(kodi_zip) as zf:
        zf.extractall(unzip_dir)
    addon_dir = find_addon_dir(unzip_dir)
    bin_dir = addon_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for old in bin_dir.iterdir():
        if old.is_file():
            old.unlink()
    shutil.copy2(arm_bin, bin_dir / "faststrm_arm64")
    shutil.copy2(amd_bin, bin_dir / "faststrm_amd64")
    log("faststrm universal 已装入双架构二进制")
    return addon_dir


def write_index(directory: Path, addon_xmls: list[bytes]) -> None:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<addons>"]
    for raw in addon_xmls:
        text = re.sub(r"^\s*<\?xml[^>]*\?>", "", raw.decode("utf-8"), count=1).strip()
        # 统一换行：Windows 来源的 addon.xml 可能是 CRLF，混进索引后
        # .gitattributes 的 eol=lf 会在 checkout 时改掉内容，使 md5 失配
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        parts.append(text)
    parts.append("</addons>")
    content = "\n".join(parts) + "\n"
    data = content.encode("utf-8")
    directory.mkdir(parents=True, exist_ok=True)
    # 用 write_bytes，避免 Windows 把 \n 转成 \r\n 导致 md5 与内容不符
    (directory / "addons.xml").write_bytes(data)
    digest = hashlib.md5(data).hexdigest()
    (directory / "addons.xml.md5").write_bytes((digest + "\n").encode("utf-8"))
    log(f"{directory.name}/addons.xml：{len(addon_xmls)} 个插件，md5={digest[:8]}…")


def build_root_index() -> None:
    """根 addons.xml 只列 repository addon 本体，作为引导页。"""
    raw = (REPO_ADDON_DIR / "addon.xml").read_bytes()
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", raw.decode("utf-8"), count=1).strip()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    content = f'<?xml version="1.0" encoding="UTF-8"?>\n<addons>\n{text}\n</addons>\n'
    data = content.encode("utf-8")
    (ROOT / "addons.xml").write_bytes(data)
    digest = hashlib.md5(data).hexdigest()
    (ROOT / "addons.xml.md5").write_bytes((digest + "\n").encode("utf-8"))
    log(f"根 addons.xml（引导页）已生成，md5={digest[:8]}…")


def pack_repository(config: dict) -> None:
    rid = config["repository"]["id"]
    version = config["repository"]["version"]
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        out = work / rid
        out.mkdir(parents=True)
        # 只带 Kodi 需要的三个文件。之前用 copytree 会把上一次生成的 zip
        # 一起复制进去，造成包里套包（705K vs 正常的 432K）。
        for name in ("addon.xml", "icon.png", "fanart.jpg"):
            source = REPO_ADDON_DIR / name
            if source.is_file():
                shutil.copy2(source, out / name)
        zip_path = REPO_ADDON_DIR / f"{rid}-{version}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(out.rglob("*")):
                if path.is_file():
                    zf.write(path, path.relative_to(work).as_posix())
        log(f"repository 本体已打包：{zip_path.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 Kodi 插件源")
    parser.add_argument("--offline", action="store_true", help="只读 cache/，不访问 GitHub")
    args = parser.parse_args()

    config = load_config()
    token = None if args.offline else (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    if not args.offline and not token:
        warn("未设置 GITHUB_TOKEN，匿名请求可能触发速率限制")

    dirs = {d["dir"]: d for d in config["kodi_dirs"]}
    staged: dict[str, dict[str, tuple[Path, bytes]]] = {name: {} for name in dirs}

    # 先清掉上一次构建的插件目录，避免旧版本残留。
    # 必须放在生成 zip 之前，否则会把本次刚落地的包一起删掉。
    for dirname in dirs:
        directory = ROOT / dirname
        directory.mkdir(parents=True, exist_ok=True)
        for child in directory.iterdir():
            if child.is_dir():
                shutil.rmtree(child)

    for plugin in config["plugins"]:
        plugin_id = plugin["id"]
        mode = plugin["mode"]
        for variant in plugin["variants"]:
            tag = variant["tag"]
            target_dirs = variant["dirs"]
            assets = None
            resolved_tag = tag
            if not args.offline:
                release = None
                try:
                    if tag == "latest" or tag.startswith("latest-"):
                        release = resolve_latest(plugin["repo"], tag, token)
                    else:
                        release = gh_api(
                            f"/repos/{plugin['repo']}/releases/tags/{tag}",
                            token,
                        )
                except Exception as exc:
                    warn(f"{plugin_id} {tag} 取 Release 失败：{exc}")
                if release:
                    resolved_tag = release.get("tag_name", tag)
                    assets = release.get("assets", [])
                    ordered = choose_assets(mode, plugin["repo"], plugin_id, assets)
                    assets = [asset for _, asset in ordered]
            elif mode == "source":
                # 离线模式没有 release 元数据，source 的 codeload 需要一个 ref；
                # 用 tag 本身（离线用户应把 tag 写成具体版本号）
                resolved_tag = tag

            with tempfile.TemporaryDirectory(prefix=f"repo-{plugin_id}-") as td:
                work = Path(td)
                if mode == "faststrm_universal":
                    kodi_zip = stage(plugin_id, tag, 0, assets, token,
                                     resolved_tag=resolved_tag)
                    arm_bin = stage(plugin_id, tag, 1, assets, token,
                                    resolved_tag=resolved_tag)
                    amd_bin = stage(plugin_id, tag, 2, assets, token,
                                    resolved_tag=resolved_tag)
                    if not (kodi_zip and arm_bin and amd_bin):
                        warn(f"{plugin_id} {tag} 资产不全，跳过")
                        continue
                    addon_src = assemble_faststrm(kodi_zip, arm_bin, amd_bin, work)
                else:
                    main_zip = stage(plugin_id, tag, 0, assets, token,
                                     repo=plugin["repo"], resolved_tag=resolved_tag)
                    if not main_zip:
                        warn(f"{plugin_id} {tag} 没有可用资产，跳过")
                        continue
                    unzip_dir = work / "unzip"
                    with zipfile.ZipFile(main_zip) as zf:
                        zf.extractall(unzip_dir)
                    addon_src = find_addon_dir(unzip_dir)

                zip_path, index_xml, assets = normalize(addon_src, work)
                for dirname in target_dirs:
                    if dirname not in dirs:
                        warn(f"{plugin_id} 目标目录 {dirname} 未在配置中，跳过")
                        continue
                    dest_dir = ROOT / dirname / plugin_id
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(zip_path, dest_dir / zip_path.name)
                    # Kodi 列表按 addons.xml 的 <assets> 路径取图，索引已指向根目录图标
                    for _, source in assets.items():
                        shutil.copy2(source, dest_dir / source.name)
                    staged[dirname][plugin_id] = (zip_path.name, index_xml)

    for dirname in dirs:
        directory = ROOT / dirname
        # 按 zip 文件名排序，让 addons.xml 条目顺序稳定
        entries = sorted(staged[dirname].values(), key=lambda item: item[0])
        write_index(directory, [xml for _, xml in entries])

    build_root_index()
    pack_repository(config)
    log("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
