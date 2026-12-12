# 雾汐插件库（repository.mistuary）

wabisabi926 的原创 Kodi 插件集中分发源。添加这个源后，可以在 Kodi 的
「从插件库安装」里安装和更新下面所有插件，不用再逐个下载 zip。

## 添加插件源

Kodi → 设置 → 插件 → 安装来源 → 添加源，地址填：

```
https://wabisabi926.github.io/repository.mistuary/
```

名字随意。然后「从插件库安装」→ Mistuary Repository →
安装 `repository.mistuary` 本体。装好后即可在同一来源里看到全部插件。

## 收录插件

| 插件 id | 说明 | Kodi 21 | Kodi 22 |
|---|---|:---:|:---:|
| `skin.mistuary` | 雾汐皮肤 | Omega 包 | main 包 |
| `script.mistuary.helper` | 皮肤必需辅助脚本 | ✓ | ✓ |
| `plugin.video.skipintro` | 跳过剧集片头片尾 | ✓ | ✓ |
| `script.keymap` | 按键映射编辑器（魔改版） | ✓ | ✓ |
| `service.faststrm` | FastStrm 后台服务（universal 包） | ✓ | ✓ |

未收录：`resource.language.zh_cn`、`service.openlist`、`plugin.audio.music`（按需后续加入）。

## 版本是怎么分的

插件源只有一个地址，但里面有两套独立索引：`kodi21/` 和 `kodi22/`。
`repository.mistuary/addon.xml` 里写两个 `<dir>`，Kodi 用**自己的主版本号**
决定读哪一套：

- `minversion="22.0.0"` → Kodi 22 及以上读 `kodi22/`
- 不带边界的兜底 `<dir>` → 其余（Kodi 21 及更早）读 `kodi21/`

只看主版本号，不看小数。Kodi 22 的 RC 版（如 `22.0-RC1`）版本号比较时
可能小于 `22.0.0` 而落到兜底，拿到 Omega 皮肤；Omega 在 22 上同样可用，
不会装不上，只是少 main 的新增内容。

真正需要区分的只有皮肤：main 要求 `xbmc.gui 5.18.0`（仅 22），
Omega 要求 `5.17.0`（21 + 22）。其余插件 21/22 通用，两套索引放同一份包。

## faststrm 的多架构

Kodi 的 `<platform>` 只有 `all / linux / windows / android / osx / ios`，
不能按 arm64 / x86_64 分流。所以 faststrm 打成 **universal 单包**：
包里同时有 `faststrm_arm64` 和 `faststrm_amd64` 两个二进制，
`service.py` 用 `platform.machine()` 在运行时选择。CoreELEC（arm）和
LibreELEC Generic（x86_64）装的是同一个包。代价是包体约 20MB。

## 维护

加插件或改目标 Kodi 版本，**只改 `tools/plugins.json`**：

```json
{
  "id": "插件 id",
  "mode": "release | source | faststrm_universal",
  "repo": "owner/repo",
  "variants": [
    { "tag": "latest 或具体 tag", "dirs": ["kodi21", "kodi22"] }
  ]
}
```

- `mode: release`：从 GitHub Release 里找 `<id>-*.zip`
- `mode: source`：Release 没有打包资产时，用自动生成的源码 zip
- `mode: faststrm_universal`：专用组装（arm64 包框架 + 两种架构二进制）
- `fix_root: true`：上游 zip 顶层目录带版本号时（如 helper），标准化时会自动重建，无需额外处理

`tag` 三种写法：

- 具体 tag（如 `v2.4.8`）：固定版本，不随上游发版变化，用于需要锁版的场景
- `latest`：取上游标为 latest 的正式版（皮肤 main 包走这个）
- `latest-<后缀>`：列出全部 Release，取 tag 以该后缀结尾且版本号最大的正式版。
  皮肤的 Omega 包由上游以 `make_latest=false` 发布，不会出现在 `/releases/latest`，
  所以用 `latest-Omega` 单独跟。

解析出的具体 tag 会用作本地 cache 的文件名，因此 `latest` 不会卡在第一次下载的包上。

皮肤的两条 variant 现在都是动态 tag：main 和 Omega 各自跟进上游最新正式版，
不用每次发版手动改 `plugins.json`。

构建脚本 `tools/build_repo.py` 做这些事：

1. 按 tag 从各仓库 Release 拉资产（`latest` 取最新正式版）
2. 解压，读包内 addon.xml 的真实 id/version，顶层目录统一重建成 `<id>/`
3. 改名为 `<id>-<version>.zip`（Kodi 按 addon.xml 的 version 拼下载路径）
4. 把 `resources/` 里的图标抽到插件目录根部，并同步改写 `addons.xml` 的 `<assets>` 路径
5. 为每个 kodi 目录生成 `addons.xml` 和 `addons.xml.md5`
6. 重新打包 repository addon 本体

CI（`.github/workflows/build.yml`）每天 02:00 UTC 跑一次，也可在 Actions 页
手动触发，或由上游发版后通过 `repository_dispatch` 触发。生成的索引提交回
main，GitHub Pages 自动发布。

皮肤 main / Omega 发版后默认要等下一次定时构建才会进索引（最长约 24 小时）。
想做到发版即更新，需在皮肤仓库 `wabisabi926/skin.mistuary` 的
`.github/workflows/release.yml` 末尾（`Upload to release` 之后）补一步：

```yaml
      - name: Notify repository rebuild
        if: steps.check.outputs.changed == 'true' || github.event.inputs.force == 'true'
        env:
          REPO_SYNC_TOKEN: ${{ secrets.REPO_SYNC_TOKEN }}
          VERSION: ${{ steps.meta.outputs.version }}${{ steps.meta.outputs.suffix }}
        run: |
          set -euo pipefail
          if [ -z "${REPO_SYNC_TOKEN}" ]; then
            echo "::warning::未配置 REPO_SYNC_TOKEN，跳过自动通知"
            exit 0
          fi
          curl -sS -o /dev/null -w '%{http_code}' -X POST \
            -H "Accept: application/vnd.github+json" \
            -H "Authorization: Bearer ${REPO_SYNC_TOKEN}" \
            https://api.github.com/repos/wabisabi926/repository.mistuary/dispatches \
            -d '{"event_type":"skin-release"}'
```

`REPO_SYNC_TOKEN` 需在本仓库配置一个对 `repository.mistuary` 有 write 权限的
PAT（GitHub 自带的 `github.token` 无法跨仓库发 dispatch）。改好的完整 workflow
已放在本地 `.workbuddy/tmp/skin-release.yml`，可直接复制上传。

本地调试（本机网络受限时用缓存）：

```bash
# 把上游 zip 命名成 <id>--<tag>--0.zip 放进 cache/（faststrm 另需 --1/--2）
python tools/build_repo.py --offline
```

## 回退

删掉 Kodi 里的源和 repository addon 即可，已安装的插件不受影响。
要整个下线，删除本仓库或关闭 GitHub Pages。
