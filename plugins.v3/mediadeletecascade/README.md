# 媒体删除联动清理

在 Jellyfin 删除一集剧时，插件核对服务端删文件日志，找到 MoviePilot 的整理记录和对应的 qBittorrent 文件。整季包还有其他视频时保留下载任务，最后一个视频删除后才清理整包。

## 安装和配置

适用于 Linux 上使用 SQLite、本地硬链接和 qBittorrent 的 MoviePilot。验证环境为 MoviePilot 3.2.17、Jellyfin 10.10.7 和 Jellyfin Webhook v17。核验依赖 Jellyfin 服务端日志格式。

1. 在 MoviePilot 插件市场添加插件源 `https://github.com/heiyumiao/MoviePilot-Plugins`，安装「媒体删除联动清理」。
2. 在 MoviePilot 配好 Jellyfin 和 qBittorrent，Jellyfin 的 API 密钥需要能读取服务端日志。确认 Jellyfin 报告的媒体文件路径、qBittorrent 报告的源文件路径分别与 MoviePilot 看到的路径一致。
3. 在 Jellyfin 的 Webhook 插件添加 Generic Destination，选择 Item Deleted 以及 Movie 和 Episode，启用 Send All Properties。把下方地址中的占位符替换为自己的配置，服务器名称含特殊字符时需进行 URL 编码。

   ```text
   http://<MoviePilot主机>:<API端口>/api/v1/webhook/?token=<MoviePilot的API_TOKEN>&source=<MoviePilot中的Jellyfin名称>
   ```

4. 在「媒体删除联动清理」填写媒体库硬链接根目录及允许清理的下载源根目录，每行一个绝对路径。两个目录应分开。配置多台 Jellyfin 时还需填写目标服务器名称。关闭其他插件（如 RemoveLink）对相同目录的删除联动，再开启「启用 Jellyfin 物理删除模式」并保存。

插件从启用后收到的新事件开始处理。日常使用选择 `production`。如果选择 `test`，请填写专用测试目录。**两种队列都会实际删除文件。**

## 删除后的结果

| 操作 | 处理结果 |
| --- | --- |
| 在 Jellyfin 删除单文件电影 | 唯一匹配后清理下载源和 MP 对应记录，种子内已无其他需保留的视频时撤种。 |
| 删除整季包的一集 | 清理这一集的源文件和整理记录，更新下载文件状态，在 qB 将这一集设为不下载。无法确认文件优先级时尝试暂停任务。 |
| 删除包内最后一个视频 | 核实剩余文件归属后移除 qB 任务、独占残留和 MP 下载总记录。 |
| 在文件管理器移走文件后重新扫库 | Jellyfin 缺少对应的主动删文件日志，下载源保留。 |

插件详情页显示处理结果。重复通知会去重，下载器暂时离线会重试。旧记录缺少种子哈希时，只有能从文件清单唯一定位才会继续。多个版本放在同一电影目录时，Jellyfin 本身可能删除整个目录。遇到无法区分版本或其他归属不明的情况，插件会保留下载源，并提示人工核对。
