"""钉钉打印集成：配置存储。

配置落盘到 JSON（默认 <app>/dingtalk-data/config.json，权限 600），
Web 页面读写它；后台服务启动时读同一份。
"""
import json
import logging
import os
import threading

LOG = logging.getLogger("dingtalk.store")

# 数据目录优先级：DINGTALK_DATA_DIR(完整路径) > DATA_DIR/TRIM_PKGVAR(应用数据根) > 代码目录旁
#
# 坑（2026-11-24 踩过）：新版启动路径只导出 DATA_DIR、不带 TRIM_PKGVAR，
# 以前只认 TRIM_PKGVAR → 退回到「代码目录旁/dingtalk-data」这个空目录，
# 表现就是钉钉页显示「未配置/未登录、服务已停止」，而真实配置和 dws 登录态
# 还好好躺在 <应用数据根>/dingtalk-data 里。
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _default_data_dir() -> str:
    explicit = os.environ.get("DINGTALK_DATA_DIR")
    if explicit:
        return explicit
    app_data_root = os.environ.get("DATA_DIR") or os.environ.get("TRIM_PKGVAR")
    if app_data_root:
        return os.path.join(app_data_root, "dingtalk-data")
    return os.path.join(APP_DIR, "dingtalk-data")


DEFAULT_DATA_DIR = _default_data_dir()

DEFAULTS = {
    # 钉钉应用
    "client_id": "",
    "client_secret": "",
    "robot_code": "",
    "card_template_id": "",
    # 谁能用
    "allow_user_ids": [],
    "allow_group_ids": [],
    # 打印
    "print_service": "http://127.0.0.1:5000",
    "printer_name": "",
    "default_color": "color",
    "default_duplex": "one-sided",
    "default_paper": "A4",
    "default_paper_type": "plain",
    "default_scaling": "fit",
    # 群监听
    "group_enabled": False,
    "group_name": "",
    "group_chat_id": "",
    "group_mode": "event",          # poll | relay（relay 需要宿主机中继）
    "group_poll_seconds": 120,
    "group_fetch_limit": 30,
    "group_skip_history": True,
    "card_target_staff_id": "",     # 空 = 发到群里
    # 卡片里 markdown 用的顶部横幅图（蓝底 + 打印机图标 + 书房打印机）
    "card_banner_url": "https://static.dingtalk.com/media/lALPM3L6nhX7sLXM8M0C7g_750_240.png",
    # v8 原生卡片的顶部背景图（纯蓝渐变，无图标/文字；图标、标题由模板组件绘制）
    "card_header_bg_url": "https://static.dingtalk.com/media/lALPD0_HseN7t23M8M0C7g_750_240.png",
    "preview_sheet": True,          # 卡片外再发一张「打印预览」长图
    "event_port": 8099,
    # 行为
    "batch_window": 8,
    "pending_ttl": 30,
    # 打印任务最长等待时间（秒）。19 页 A4 彩色实测 536 秒，
    # 原来 300 秒一到就判超时→卡片显示"打印失败"，现在默认 1 小时，
    # 且超时只表示"停止主动刷新"，不再等于失败。
    "job_timeout": 3600,
}


class Settings:
    """把 JSON 配置包装成和原来 env 版 Config 一样的属性访问。"""

    def __init__(self, data: dict, data_dir: str):
        merged = dict(DEFAULTS)
        merged.update({k: v for k, v in (data or {}).items() if k in DEFAULTS})
        self._raw = merged
        self.data_dir = data_dir
        self.inbox_dir = os.path.join(data_dir, "inbox")
        self.request_timeout = 60
        self.dws_bin = os.path.join(data_dir, "dws", "dws")
        self.dws_config_dir = os.path.join(data_dir, "dws", "config")
        self.dws_keychain_dir = os.path.join(data_dir, "dws", "keychain")
        # 常量
        self.default_orientation = "portrait"
        self.group_catchup_seconds = 600
        self.__dict__["allow_user_ids"] = self._as_list(merged.get("allow_user_ids"))
        self.__dict__["allow_group_ids"] = self._as_list(merged.get("allow_group_ids"))
        # 老配置里存的是 300 秒：对多页文档来说必然误判，统一抬到至少 30 分钟
        try:
            self._raw["job_timeout"] = max(1800, int(self._raw.get("job_timeout") or 3600))
        except (TypeError, ValueError):
            self._raw["job_timeout"] = 3600

    @staticmethod
    def _as_list(v) -> list:
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        return [x.strip() for x in str(v or "").replace("，", ",").split(",") if x.strip()]

    def __getattr__(self, name):
        if name in self._raw:
            return self._raw[name]
        raise AttributeError(name)

    def to_dict(self) -> dict:
        d = dict(self._raw)
        d["allow_user_ids"] = self.allow_user_ids
        d["allow_group_ids"] = self.allow_group_ids
        return d

    def validate(self) -> None:
        if not self.client_id or not self.client_secret:
            raise SystemExit("缺少钉钉应用凭证（client_id / client_secret）")
        if not self.robot_code:
            self._raw["robot_code"] = self.client_id
        os.makedirs(self.inbox_dir, exist_ok=True)


class Store:
    def __init__(self, data_dir: str = None):
        self.data_dir = data_dir or os.environ.get("DINGTALK_DATA_DIR") or DEFAULT_DATA_DIR
        os.makedirs(self.data_dir, exist_ok=True)
        self.path = os.path.join(self.data_dir, "config.json")
        self._lock = threading.Lock()

    def load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {}
        except Exception as exc:
            LOG.warning("读取配置失败：%s", exc)
            return {}

    def save(self, data: dict) -> dict:
        with self._lock:
            # 以现有配置为底，只覆盖前端提交的字段（避免部分更新把其他项重置成默认值）
            merged = dict(DEFAULTS)
            merged.update(self.load())
            for key, value in (data or {}).items():
                if key.startswith("_"):
                    continue
                if key in ("client_secret", "card_template_id") and not value:
                    continue          # 留空表示不修改
                merged[key] = value
            with open(self.path, "w", encoding="utf-8") as fh:
                json.dump(merged, fh, ensure_ascii=False, indent=2)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            return merged

    def settings(self) -> Settings:
        return Settings(self.load(), self.data_dir)

    def public(self) -> dict:
        """给前端的安全视图（敏感字段脱敏）。"""
        d = self.load()
        out = dict(DEFAULTS)
        out.update(d)
        secret = out.get("client_secret") or ""
        out["client_secret"] = ("*" * 8 + secret[-4:]) if secret else ""
        out["has_secret"] = bool(secret)
        out["_data_dir"] = self.data_dir
        return out


store = Store()
