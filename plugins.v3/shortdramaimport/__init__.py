"""通过 MoviePilot 内置调度器自动补录短剧。"""

from datetime import datetime
from threading import Event

from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.scheduler import add_plugin_once_job, remove_plugin_once_job

from app.sdk.events import eventmanager
from app.schemas.types import ChainEventType
from .collector import Collector
from .recognition import Recognition


class ShortDramaImport(_PluginBase):
    """在本地短剧下载完成后核验季集并补录。"""

    plugin_name = "短剧自动补录"
    plugin_desc = (
        "核查短剧缺集与重复视频，异常包暂停补录。TMDB、豆瓣识别失败时可用 DeepSeek 核对候选，预览通过后硬链接补录。"
    )
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.3.0"
    plugin_label = "媒体整理"
    plugin_author = "heiyu"
    author_url = "https://github.com/heiyumiao/MoviePilot-Plugins"
    plugin_config_prefix = "shortdramaimport_"
    plugin_order = 95
    auth_level = 1
    _enabled = False
    _stop = None
    _cfg = {}
    _resolver = None
    defaults = {
        "enabled": False, "interval": 5, "onlyonce": False, "allow_local": False,
        "scan": True, "downloader": "", "douban": False, "observe": True,
        "short": True, "align_tmdb": True, "deepseek": False,
    }

    def init_plugin(self, config=None):
        """载入配置，使用宿主提供的单次和周期任务。"""
        self.stop_service()
        self._stop = Event()
        self._cfg = {**self.defaults, **(config or {})}
        if config and "allow_local" not in config and "interval" in config and "scan" not in config:
            self._cfg["allow_local"] = True
        self._enabled = self._cfg.get("enabled") is True
        if self._enabled and self._cfg["douban"]:
            self._resolver = Recognition(self._cfg, self.systemconfig, self.get_data_path() / "aliases.json")
        try:
            self._minutes = max(1, min(1440, int(self._cfg.get("interval") or 5)))
        except (ValueError, TypeError):
            self._minutes = 5
        if self._cfg.get("onlyonce"):
            self._cfg["onlyonce"] = False
            self.update_config(self._cfg)
            if self._enabled and self._cfg["scan"]:
                ok = add_plugin_once_job(
                    self.__class__.__name__,
                    "check",
                    self.check,
                    "短剧自动补录 · 立即检查",
                    delay_seconds=3,
                )
                if not ok:
                    logger.warning("短剧自动补录未能安排单次检查，将按配置周期执行")

    def get_state(self):
        """读取启用状态。"""
        return self._enabled

    def get_service(self):
        """注册 MoviePilot 后台服务。"""
        if not self._enabled or not self._cfg["scan"]:
            return []
        return [
            {
                "id": self.__class__.__name__ + ".Scan",
                "name": self.plugin_name,
                "trigger": "interval",
                "func": self.check,
                "kwargs": {"minutes": self._minutes},
            }
        ]

    def check(self):
        """在插件数据目录中维护检查进度，只记录非敏感摘要。"""
        stop = self._stop
        if not self._enabled or not self._cfg["scan"] or stop is None or stop.is_set():
            return
        report = {"time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        try:
            directory = Recognition.short_root(self.systemconfig)
            if not (directory and directory.get("library_storage") == "local"
                    and directory.get("transfer_type") == "link" and directory.get("library_path")
                    and not directory.get("library_type_folder") and not directory.get("library_category_folder")):
                raise ValueError("请配置唯一的本地短剧硬链接目录，关闭额外的类型和分类子目录")
            resolver = self._active() if self._cfg.get("deepseek") is True and not self._cfg["observe"] else None
            runner = Collector(
                self.get_data_path(),
                settings.CONFIG_PATH / "user.db",
                f"http://127.0.0.1:{settings.PORT}{settings.API_V1_STR}/",
                settings.API_TOKEN,
                stop.is_set,
                source=directory["download_path"], library=directory["library_path"],
                downloader=self._cfg.get("downloader") or "", allow_local=self._cfg["allow_local"],
                fallback=resolver.choose_pack if resolver else None,
            )
            report.update(runner.run())
        except BlockingIOError:
            logger.info("短剧自动补录仍在执行，本次跳过")
            return
        except ValueError as exc:
            report["issues"] = [str(exc)[:100] if type(exc) is ValueError else "配置或响应格式有误"]
        except Exception as exc:
            report["issues"] = [
                f"检查失败（{type(exc).__name__}），请检查目录、服务及连接配置。"
            ]
        if stop.is_set():
            return
        report["summary"] = (
            "核对 {} 个下载目录，{} 个有变化，已记录 {} 个文件，{} 个待确认。".format(
                report.get("folders", 0),
                report.get("changed", 0),
                report.get("tracked", 0),
                report.get("submitted", 0),
            )
        )
        previous = self.get_data("last") or {}
        if report.get("issues"):
            report["summary"] += f" 本次有 {len(report['issues'])} 项需要复核。"
        self.save_data("last", report)
        logger.info("短剧自动补录 " + report["summary"])
        for item in report.get("info", []):
            logger.info(item)
        for item in report.get("issues", []):
            if item not in (previous.get("issues") or []):
                logger.warning(item)
        if previous.get("issues") and not report.get("issues"):
            logger.info("本次核对未发现待复核项目")

    def stop_service(self):
        """插件停用或重载时取消未触发的检查，通知运行中的任务停止。"""
        self._enabled = False
        if self._resolver:
            self._resolver._enabled = False
            self._resolver = None
        if self._stop is not None:
            self._stop.set()
            remove_plugin_once_job(self.__class__.__name__, "check")

    def _active(self):
        """与旧版并存时让独立插件处理事件，避免重复识别和写入。"""
        if self._enabled and self._resolver:
            legacy = self.get_config("DoubanFallback") or {}
            if not legacy.get("enabled"):
                return self._resolver
        return None

    @eventmanager.register(ChainEventType.MediaRecognize)
    def recognize(self, event):
        if resolver := self._active():
            resolver.recognize(event)

    @eventmanager.register(ChainEventType.ResourceDownload)
    def download(self, event):
        if resolver := self._active():
            resolver.download(event)

    @eventmanager.register(ChainEventType.TransferRenameBuild)
    def align_series(self, event):
        if resolver := self._active():
            resolver.align_series(event)

    def get_module(self):
        return {"metadata_nfo": self.metadata_nfo}

    def metadata_nfo(self, meta, mediainfo, season=None, episode=None, **kwargs):
        if resolver := self._active():
            return resolver.metadata_nfo(meta, mediainfo, season, episode, **kwargs)
        return None

    @staticmethod
    def get_command():
        """不注册远程命令。"""
        return []

    def get_api(self):
        """不额外开放网络接口。"""
        return []

    def get_form(self):
        """返回宿主原生配置表单和默认值。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "enabled",
                            "label": "启用短剧自动补录",
                            "color": "primary",
                        },
                    },
                    *[{"component": "VSwitch", "props": {"model": field, "label": label}}
                      for field, label in (
                          ("douban", "启用豆瓣补识别（请先关闭独立豆瓣补识别插件）"),
                          ("observe", "仅记录豆瓣匹配，不修改识别结果、目录及 NFO"),
                          ("deepseek", "整包识别失败时用 DeepSeek 核对候选（发送剧名、年份、季号、集数及豆瓣候选）"),
                          ("short", "核对短剧整包标记并指定下载目录"),
                          ("align_tmdb", "统一分季目录和整剧 NFO 的主剧名、年份及来源 ID"),
                          ("scan", "定期核对完成的 qBittorrent 下载并补录"),
                      )],
                    {"component": "VTextField", "props": {"model": "downloader",
                        "label": "qBittorrent 下载器名称（仅有一个时可留空）"}},
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "interval",
                            "label": "检查间隔（分钟）",
                            "type": "number",
                            "min": 1,
                            "max": 1440,
                            "hint": "每次检查已完成至少 2 分钟的下载。",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "allow_local",
                            "label": "识别失败时使用随包 NFO",
                            "hint": "仅限片名、总集数和第一季集号全部吻合的整包。",
                            "persistent-hint": True,
                        },
                    },
                    {
                        "component": "VSwitch",
                        "props": {"model": "onlyonce", "label": "保存后立即检查一次"},
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": "使用 MoviePilot 的短剧目录，只做硬链接，跳过已处理文件和重复辅种。豆瓣仅记录模式不会暂停定时补录。",
                        },
                    },
                ],
            }
        ], dict(self.defaults)

    def get_page(self):
        """展示最近一次实际检查和需要复核的目录。"""
        data = self.get_data("last") or {}
        if not data:
            return [
                {
                    "component": "VAlert",
                    "props": {
                        "type": "info",
                        "text": "尚无检查记录。启用后可在设置中选择立即检查。",
                    },
                }
            ]
        items = [
            {
                "component": "VAlert",
                "props": {
                    "type": "warning" if data.get("issues") else "success",
                    "variant": "tonal",
                    "title": "最近检查 · " + data["time"],
                    "text": data["summary"],
                },
            }
        ]
        for key, level in [("issues", "warning"), ("info", "info")]:
            for text in data.get(key, []):
                items.append(
                    {
                        "component": "VAlert",
                        "props": {"type": level, "variant": "tonal", "text": text},
                    }
                )
        return items
