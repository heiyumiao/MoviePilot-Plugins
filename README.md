# Heiyumiao MoviePilot Plugins

这是 `heiyumiao` 的个人 MoviePilot 插件源，目前只保留自用和测试插件。

插件源地址：

```text
https://github.com/heiyumiao/MoviePilot-Plugins
```

## 插件列表

### MediaResidueCleaner / 媒体残留清理

按源文件夹和目标媒体库文件夹核对硬链接，同时读取 MoviePilot 媒体整理历史，辅助找出整理后遗留的原始下载文件。

主要用途：

- 扫描源目录和目标媒体库目录，按 inode 判断硬链接是否仍存在。
- 读取 MoviePilot `transferhistory` 等媒体整理历史作为辅助判断。
- 源文件和目标硬链接都存在时只展示，不计入可释放空间。
- 只对可疑残留提供手动删除按钮，删除前校验路径、大小和 inode。

插件目录：

```text
plugins.v2/mediaresiduecleaner
```

### MediaDeleteCascade / 媒体删除联动清理

**MoviePilot V3 · 0.6.1** 需要 MoviePilot 3.3.7 或更高版本。详见 [安装、升级与使用说明](./plugins.v3/mediadeletecascade/README.md)。

- Jellyfin 删除媒体后，核对原种、IYUU 辅种和其他媒体库引用。删除单集时保留整季包的其余内容。
- 普通订阅优先选择单部不超过 20 GiB、单季不超过 50 GiB 的 4K。缺少合适版本时依次尝试 1080p、720p、最小的超限 4K。
- 新完结剧集可预览整季换版、保留旧版或验收后自动清理。换版默认关闭，电影只参与订阅筛选。

V3 源码在 [plugins.v3/mediadeletecascade](./plugins.v3/mediadeletecascade/)。[V2 旧版](./plugins.v2/mediadeletecascade/) 继续独立维护。

### ShortDramaImport / 短剧自动补录

MoviePilot V3 插件。TMDB 未命中时，可按豆瓣正名、又名或自定义别名补识别，统一分季目录和整剧 NFO。定时核对 qBittorrent 已完成的短剧，列出缺集和内容完全相同的视频，暂停异常包的自动补录。可选用 DeepSeek 核对常规识别失败的整包候选。

插件目录为 `plugins.v3/shortdramaimport`。配置和旧版迁移步骤见 [短剧自动补录说明](./plugins.v3/shortdramaimport/README.md)。

## 使用方式

在 MoviePilot 的插件市场中添加第三方插件源：

```text
https://github.com/heiyumiao/MoviePilot-Plugins
```

如果插件市场缓存没有立即刷新，可以等待缓存过期，或重启 MoviePilot 后重新进入插件市场。

## 仓库内容

- `package.v2.json`：MoviePilot V2 插件市场索引。
- `package.v3.json` 和 `plugins.v3/` 包含 MoviePilot V3 的市场索引和插件源码。
- `plugins.v2/`：插件源码。
- `icons/`：插件图标。
- `docs/`：保留的官方开发文档，方便后续维护插件。
- `README.official.md`：官方原 README 备份。

## 开发备注

这个仓库不是官方全量插件市场，只作为个人插件源使用。官方仓库和开发文档见：

- https://github.com/jxxghp/MoviePilot-Plugins
- [官方原 README](./README.official.md)
- [V2 插件开发指南](./docs/V2_Plugin_Development.md)
