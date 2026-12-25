"""music_follow：音乐跟人走（TrackFerry handoff + 人在传感器）。

推荐通过 Home Assistant UI 配置：设置 → 设备与服务 → 添加集成 → 搜索 Music Follow。
安装时填写 TrackFerry 地址和管理密码，系统自动扫描音箱，逐个绑定人在传感器与参数；
之后可在集成「配置」里随时增删音箱、调整节奏参数，无需改任何文件。
旧版 configuration.yaml 写法仍兼容（仅在没有 UI 配置入口时启用）。

原理
----
TrackFerry 的管理端已有「切换输出 / 交接」(handoff)：
  GET  /api/devices/{src}/handoff       读源音箱当前队列 + 曲目 + 进度
  POST /api/devices/{dst}/handoff       让目标音箱从同一位置接着放
  POST /api/devices/{src}/handoff/pause 暂停源音箱（带 run_id）
本集成每秒轮询 TrackFerry 的 HA 状态接口，用人在传感器跟踪用户当前所在房间；
一旦换房间，就把「用户上一房间正在听的那一路」接力过去，并暂停其他房间的播放
（单流独占）。多路同时播放持续数秒也会自动收敛到一路，避免全屋乱套。

服务：
  music_follow.status      (SupportsResponse.ONLY)  当前状态 / 最近事件
  music_follow.enable
  music_follow.disable
  music_follow.set_dry_run {dry_run: bool}
  music_follow.handoff     {source: room, target: room, dry_run?: bool}
  music_follow.reset       {clear_cooldown?: bool}
  music_follow.outages     (SupportsResponse.ONLY)  音箱掉线档案汇总
  music_follow.scan_speakers (SupportsResponse.ONLY) 重新扫描 TrackFerry 音箱列表
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import json
import logging
import time
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse

from .outage_monitor import OutageMonitor

_LOGGER = logging.getLogger(__name__)

DOMAIN = "music_follow"
VERSION = "2026-12-26-sensor-compat"
TF_URL_DEFAULT = ""
TF_PASSWORD_DEFAULT = ""

# 传感器的「有人」取值因品牌/接入方式而异，统一用精确白名单判断（不是子串匹配，
# 避免 unoccupied 被 occupied、no_presence 被 presence 误判成有人）：
#   米家/小米 Home 中文枚举：有人
#   binary_sensor（PIR / 毫米波 / FP2 / ESPHome / 模板 / 分组）：on
#   涂鸦 / 通用英文枚举：occupied / presence / present / detected / motion ...
#   device_tracker / person：home
#   input_boolean：on
_OCC_ON_RAW = {
    # 英文 / 通用
    "on", "true", "yes", "1", "home", "occupied", "occupancy", "presence",
    "present", "detected", "detection", "motion", "moving", "move", "static",
    "still", "active", "inside", "person", "someone", "occupied_detected",
    "presence_detected", "micro_motion", "large", "small",
    # 中文
    "有人", "有人存在", "检测到有人", "检测到人", "有人活动", "有人在",
    "存在", "有目标", "有人员", "人员存在", "活动", "静止", "在位", "在家",
}
OCC_ON = {s.lower() for s in _OCC_ON_RAW}
# 传感器 unknown / unavailable：保持原判定，不当作「无人」，避免掉线触发假接力
OCC_UNKNOWN = {"unknown", "unavailable", "无", "未知", "不可用", "离线"}

# 房间表：key -> 名字 / TrackFerry 的 speaker_id / 判定有人的实体 / 有人需持续多少秒
ROOMS: dict[str, dict[str, Any]] = {}

# 源房间空了至少这么久（秒）才考虑搬走（传感器自身的无人判定时间已经在前面）
SRC_MIN_EMPTY = 5.0
# 目标房间「变有人」的时间必须不早于「源房间变无人」之前这么多秒（容忍传感器先后/延时）
TARGET_WINDOW = 90.0
# 目标房间「有人」太久（比如早就坐在里面）不算「刚走过去」，避免音乐被抢进别的房间
MAX_TARGET_AGE = 150.0
# 一次接力后的冷却，防抖/防来回（单流独占已有房间变化判定，12s 足够）
COOLDOWN = 12.0
# 多路同时播放持续超过这么久才收敛（避开 handoff 过程中源尚未暂停的瞬态）
MULTI_PLAY_GRACE = 4.0

# ---------- 快速接力（压到 1 分钟内） ----------
# 北卧/主卧的米家人在传感器在「人离开后」要 3~4 分钟才上报无人，
# 因此不能傻等源房间报无人；改为「目标房间新有人」驱动：
# 目标房间刚有人并稳定 fast_dwell 秒，且其「有人」时间明显晚于源房间
# 「有人」时间（人先在源房间待过，再出现在目标房间），就判定人已走过去。
FAST_ENABLED = True
FAST_DWELL_DEFAULT = 12.0    # 卧室/客餐厅：有人持续 12 秒即可接力
FAST_DWELL_SLOW = 15.0       # 厨房/卫生间：略长，减少路过误触发
FAST_MIN_SRC_STAY = 20.0     # 源房间「有人」至少持续 20 秒（不是刚进门）
FAST_MIN_GAP = 5.0           # 目标「有人」时间必须晚于源「有人」至少 5 秒
FAST_MAX_TARGET_AGE = 90.0   # 目标「有人」超过 90 秒不算「刚走过去」
FAST_SLOW_ROOMS = {"chu_fang", "zhu_wei", "gong_wei"}

# 可在 UI「选项」中调整的全局节奏参数及默认值
DEFAULT_PARAMS: dict[str, Any] = {
    "enabled": True,
    "dry_run": False,
    "interval": 1.0,
    "src_min_empty": SRC_MIN_EMPTY,
    "target_window": TARGET_WINDOW,
    "max_target_age": MAX_TARGET_AGE,
    "cooldown": COOLDOWN,
    "multi_play_grace": MULTI_PLAY_GRACE,
    "fast_enabled": FAST_ENABLED,
    "fast_dwell_default": FAST_DWELL_DEFAULT,
    "fast_dwell_slow": FAST_DWELL_SLOW,
    "fast_min_src_stay": FAST_MIN_SRC_STAY,
    "fast_min_gap": FAST_MIN_GAP,
    "fast_max_target_age": FAST_MAX_TARGET_AGE,
}


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


class MusicFollow:
    def __init__(self, hass: HomeAssistant, conf: dict[str, Any]) -> None:
        self.hass = hass
        self.enabled: bool = bool(conf.get("enabled", DEFAULT_PARAMS["enabled"]))
        self.dry_run: bool = bool(conf.get("dry_run", DEFAULT_PARAMS["dry_run"]))
        self.password: str = str(conf.get("password") or TF_PASSWORD_DEFAULT)
        self.tf_url: str = str(conf.get("tf_url") or TF_URL_DEFAULT).rstrip("/")
        self.interval: float = float(conf.get("interval", DEFAULT_PARAMS["interval"]))
        # 房间表与节奏参数：UI 配置（config entry）优先，缺省用内置默认值
        raw_rooms = conf.get("rooms")
        if isinstance(raw_rooms, dict) and raw_rooms:
            self.rooms: dict[str, dict[str, Any]] = {
                str(k): {
                    "name": str(v.get("name") or k),
                    "speaker_id": str(v["speaker_id"]),
                    "presence": [str(e) for e in (v.get("presence") or []) if e],
                    "dwell": float(v.get("dwell", 25)),
                    "empty_delay": float(v.get("empty_delay", 0)),
                    "slow": bool(v.get("slow", False)),
                }
                for k, v in raw_rooms.items()
                if isinstance(v, dict) and v.get("speaker_id")
            }
        else:
            self.rooms = ROOMS
        _slow = conf.get("slow_rooms")
        if isinstance(_slow, (list, set, tuple)):
            self.slow_rooms: set[str] = {str(k) for k in _slow}
        elif raw_rooms:
            self.slow_rooms = {k for k, v in self.rooms.items() if v.get("slow")}
        else:
            self.slow_rooms = set(FAST_SLOW_ROOMS)
        self.src_min_empty = float(conf.get("src_min_empty", DEFAULT_PARAMS["src_min_empty"]))
        self.target_window = float(conf.get("target_window", DEFAULT_PARAMS["target_window"]))
        self.max_target_age = float(conf.get("max_target_age", DEFAULT_PARAMS["max_target_age"]))
        self.cooldown = float(conf.get("cooldown", DEFAULT_PARAMS["cooldown"]))
        self.multi_play_grace = float(conf.get("multi_play_grace", DEFAULT_PARAMS["multi_play_grace"]))
        self.fast_enabled = bool(conf.get("fast_enabled", DEFAULT_PARAMS["fast_enabled"]))
        self.fast_dwell_default = float(conf.get("fast_dwell_default", DEFAULT_PARAMS["fast_dwell_default"]))
        self.fast_dwell_slow = float(conf.get("fast_dwell_slow", DEFAULT_PARAMS["fast_dwell_slow"]))
        self.fast_min_src_stay = float(conf.get("fast_min_src_stay", DEFAULT_PARAMS["fast_min_src_stay"]))
        self.fast_min_gap = float(conf.get("fast_min_gap", DEFAULT_PARAMS["fast_min_gap"]))
        self.fast_max_target_age = float(conf.get("fast_max_target_age", DEFAULT_PARAMS["fast_max_target_age"]))

        # 人在传感器状态
        self._occ: dict[str, bool | None] = {k: None for k in self.rooms}
        self._occ_since: dict[str, float | None] = {k: None for k in self.rooms}
        self._empty_since: dict[str, float | None] = {k: None for k in self.rooms}

        # HTTP 会话与登录态
        self._session: aiohttp.ClientSession | None = None
        self._logged_in = False
        self._login_lock = asyncio.Lock()

        # 控制
        self._lock = asyncio.Lock()
        self._cooldown_until = 0.0
        self._task: asyncio.Task | None = None
        self._pending_pause: tuple[str, Any] | None = None
        self._pending_pause_at = 0.0
        # 单流独占：用户当前所在房间 / 上一次确认时间 / 多路播放持续起点
        self._last_dst: str | None = None
        self._last_dst_since: float | None = None
        self._multi_since: float | None = None

        # 可观测信息
        self._events: deque[tuple[str, str]] = deque(maxlen=40)
        self._last_error: str = ""
        self._warned: dict[str, float] = {}

    # ------------------------------------------------------------------ log
    def _event(self, text: str, level: int = logging.INFO) -> None:
        self._events.append((_now_hms(), text))
        _LOGGER.log(level, "music_follow: %s", text)

    def _warn_once(self, key: str, text: str, gap: float = 60.0) -> None:
        now = time.monotonic()
        if now - self._warned.get(key, -1e9) < gap:
            return
        self._warned[key] = now
        self._last_error = text
        _LOGGER.warning("music_follow: %s", text)

    # ------------------------------------------------------ 人在传感器状态机
    @staticmethod
    def _state_occupied(state_obj: Any) -> bool | None:
        """把各类人在传感器的状态规整为 True / False / None（未知/离线）。"""
        if state_obj is None:
            return None
        raw = str(getattr(state_obj, "state", "") or "").strip()
        if not raw:
            return None
        low = raw.lower()
        if low in OCC_UNKNOWN:
            return None
        if low in OCC_ON:
            return True
        return False

    def _room_occupied(self, cfg: dict[str, Any]) -> bool | None:
        """任一实体为有人即有人；全部未知/离线时返回 None（保持上一状态）。"""
        entities = cfg.get("presence") or []
        if not entities:
            return False
        vals = [self._state_occupied(self.hass.states.get(eid)) for eid in entities]
        if any(v is True for v in vals):
            return True
        if all(v is None for v in vals):
            return None
        return False

    def _update_rooms(self) -> None:
        now = time.monotonic()
        for key, cfg in self.rooms.items():
            cur = self._room_occupied(cfg)
            if cur is None:
                # 传感器全部 unavailable/unknown：保留原判定，不误报有人/无人
                continue
            prev = self._occ[key]
            if prev is None:
                # 启动时只记当前态，不设时间戳：避免一启动就误判“刚有人/刚无人”
                self._occ[key] = cur
                continue
            if cur != prev:
                self._occ[key] = cur
                if cur:
                    self._occ_since[key] = now
                    self._empty_since[key] = None
                else:
                    self._empty_since[key] = now
                    self._occ_since[key] = None
                self._event(f"{cfg['name']}：{'有人' if cur else '无人'}")

    # ---------------------------------------------------------- 播放源判定
    def _active_room(self, speakers: list[dict[str, Any]]) -> tuple[str | None, dict[str, dict[str, Any]]]:
        """返回 (正在由 TrackFerry 播放的音箱所在房间 key, speaker_id->speaker)。"""
        by_id = {s.get("speaker_id"): s for s in speakers if isinstance(s, dict)}
        playing: list[tuple[str, dict[str, Any]]] = []
        for key, cfg in self.rooms.items():
            s = by_id.get(cfg["speaker_id"])
            if not s:
                continue
            if s.get("state") == "playing" and s.get("source_kind") == "trackferry":
                playing.append((key, s))
        if not playing:
            return None, by_id
        if len(playing) > 1:
            # 多台同时放（罕见）：用 play_id 最新的一台
            playing.sort(key=lambda ks: (ks[1].get("play_id") or -1))
            _LOGGER.debug("music_follow: 多台 TrackFerry 音箱在放: %s", [k for k, _ in playing])
        return playing[-1][0], by_id

    def _pick_target(self, src_key: str, now: float, by_id: dict[str, dict[str, Any]]) -> str | None:
        es = self._empty_since.get(src_key)
        if es is None or now - es < self.src_min_empty:
            return None
        # 传感器自身「无人」上报可能远晚于人实际离开（北卧实测约 4 分钟）；
        # 回推源房间无人时间，才能正确判断目标房间是不是「刚走过去」
        src_delay = float(self.rooms[src_key].get("empty_delay", 0))
        es_eff = es - src_delay
        best_key: str | None = None
        best_since = -1.0
        for key, cfg in self.rooms.items():
            if key == src_key:
                continue
            if self._occ.get(key) is not True:
                continue
            since = self._occ_since.get(key)
            if since is None:
                continue
            # 不是“刚刚过来”的房间（比如本来就有人在睡的卧室）不接
            if since < es_eff - self.target_window:
                continue
            if now - since > self.max_target_age + src_delay:
                continue
            if now - since < float(cfg.get("dwell", 25)):
                continue
            s = by_id.get(cfg["speaker_id"])
            # 注意：online 是「上次同步时是否在线」可能过时，餐厅音箱的 stale 也不准；
            # 是否真的能用交给后面的 handoff 接口判断（失败只记日志，不动源）
            if not s:
                continue
            if s.get("mode") != "takeover":
                continue
            if s.get("state") == "playing":
                continue  # 目标自己在放别的，别覆盖
            if since > best_since:
                best_key, best_since = key, since
        return best_key

    def _pick_target_fast(
        self, src_key: str, now: float, by_id: dict[str, dict[str, Any]]
    ) -> str | None:
        """不等源房间报「无人」，用「目标房间新有人」判定人已离开源房间。"""
        if not self.fast_enabled:
            return None
        src_since = self._occ_since.get(src_key)
        if src_since is None or now - src_since < self.fast_min_src_stay:
            return None
        best_key: str | None = None
        best_since = -1.0
        for key, cfg in self.rooms.items():
            if key == src_key:
                continue
            if self._occ.get(key) is not True:
                continue
            since = self._occ_since.get(key)
            if since is None:
                continue
            # 目标「有人」必须明显晚于源「有人」：说明是先待在源房间，再去了目标房间
            if since < src_since + self.fast_min_gap:
                continue
            age = now - since
            dwell = self.fast_dwell_slow if key in self.slow_rooms else self.fast_dwell_default
            if age < dwell or age > self.fast_max_target_age:
                continue
            s = by_id.get(cfg["speaker_id"])
            if not s or s.get("mode") != "takeover" or s.get("state") == "playing":
                continue
            if since > best_since:
                best_key, best_since = key, since
        return best_key

    # --------------------------------------------------- 单流独占：位置与收敛
    def _find_destination(self, now: float) -> tuple[str | None, float | None]:
        """找出「用户当前所在房间」：最近变有人且已稳定的那间。"""
        best_key: str | None = None
        best_since: float | None = None
        for key, cfg in self.rooms.items():
            if self._occ.get(key) is not True:
                continue
            since = self._occ_since.get(key)
            if since is None:
                continue
            dwell = self.fast_dwell_slow if key in self.slow_rooms else self.fast_dwell_default
            age = now - since
            if age < dwell or age > self.fast_max_target_age:
                continue
            if best_since is None or since > best_since:
                best_key, best_since = key, since
        return best_key, best_since

    def _pick_keep(self, playing: list[tuple[str, dict[str, Any]]]) -> str:
        """多路同时播放时保留哪一路：优先用户当前房间，否则 play_id 最新。"""
        for key, _ in playing:
            if key == self._last_dst:
                return key
        return max(playing, key=lambda ks: (ks[1].get("play_id") or -1))[0]

    async def _pause_others(
        self,
        playing: list[tuple[str, dict[str, Any]]],
        keep_keys: set[str],
    ) -> None:
        """暂停指定播放中的音箱（keep_keys 之外的）。"""
        for key, _s in playing:
            if key in keep_keys:
                continue
            sid = self.rooms[key]["speaker_id"]
            try:
                await self._web("POST", f"/api/devices/{sid}/control", {"action": "pause"})
                self._event(f"单流独占：暂停 {self.rooms[key]['name']}")
            except Exception as err:  # noqa: BLE001
                self._warn_once(f"pause_{key}", f"暂停 {self.rooms[key]['name']} 失败: {err}", gap=30.0)

    # -------------------------------------------------------------- HTTP
    def _tfha_token(self) -> str | None:
        try:
            entries = self.hass.config_entries.async_entries("trackferry")
        except Exception:  # noqa: BLE001
            return None
        for entry in entries:
            data = getattr(entry, "data", None) or {}
            token = data.get("token")
            if token:
                return str(token)
        return None

    async def _ensure_login(self) -> bool:
        if self._logged_in:
            return True
        async with self._login_lock:
            if self._logged_in:
                return True
            if self._session is None:
                return False
            try:
                async with self._session.post(
                    self.tf_url + "/api/login",
                    json={"password": self.password, "remember": True},
                    headers={"X-Requested-With": "trackferry"},
                ) as resp:
                    if resp.status == 200:
                        self._logged_in = True
                        return True
                    text = await resp.text()
                    self._last_error = f"TrackFerry 登录失败 HTTP {resp.status}: {text[:120]}"
            except aiohttp.ClientError as err:
                self._last_error = f"TrackFerry 登录异常: {type(err).__name__}"
            _LOGGER.warning("music_follow: %s", self._last_error)
            return False

    async def _web(self, method: str, path: str, payload: Any = None) -> dict[str, Any]:
        """带管理会话的 TrackFerry Web API 调用（401 时自动重登一次）。"""
        if self._session is None:
            raise RuntimeError("session 未初始化")
        for attempt in (0, 1):
            if not await self._ensure_login():
                raise RuntimeError(self._last_error or "TrackFerry 登录失败")
            try:
                async with self._session.request(
                    method, self.tf_url + path, json=payload,
                    headers={"X-Requested-With": "trackferry"},
                ) as resp:
                    text = await resp.text()
                    if resp.status == 401 and attempt == 0:
                        self._logged_in = False
                        continue
                    if resp.status not in (200, 202, 204):
                        raise RuntimeError(
                            f"{method} {path} → HTTP {resp.status}: {text[:160]}"
                        )
                    if not text:
                        return {}
                    try:
                        data = json.loads(text)
                    except ValueError:
                        return {"raw": text[:200]}
                    return data if isinstance(data, dict) else {"data": data}
            except aiohttp.ClientError as err:
                raise RuntimeError(f"{method} {path}: {type(err).__name__} {err}") from err
        raise RuntimeError("TrackFerry 登录失败")

    async def _get_speakers(self, token: str) -> list[dict[str, Any]] | None:
        if self._session is None:
            return None
        try:
            async with self._session.get(
                self.tf_url + "/api/ha/state",
                headers={"Authorization": f"Bearer {token}"},
            ) as resp:
                if resp.status != 200:
                    self._warn_once(f"ha_state_{resp.status}", f"/api/ha/state HTTP {resp.status}")
                    return None
                data = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            self._warn_once("ha_state_err", f"/api/ha/state 失败: {type(err).__name__}")
            return None
        speakers = data.get("speakers") if isinstance(data, dict) else None
        return speakers if isinstance(speakers, list) else None

    # ----------------------------------------------------------- 接力动作
    async def do_handoff(
        self, src_key: str, dst_key: str, manual: bool = False, dry_run: bool | None = None
    ) -> bool:
        if src_key not in self.rooms or dst_key not in self.rooms or src_key == dst_key:
            raise ValueError(f"房间参数不对: {src_key} -> {dst_key}")
        src, dst = self.rooms[src_key], self.rooms[dst_key]
        dry = self.dry_run if dry_run is None else bool(dry_run)
        async with self._lock:
            t0 = time.time()
            data = await self._web("GET", f"/api/devices/{src['speaker_id']}/handoff")
            t1 = time.time()
            items = data.get("items")
            idx = data.get("index")
            if (not isinstance(items, list) or not items
                    or not isinstance(idx, int) or not (0 <= idx < len(items))):
                raise RuntimeError(f"读源队列异常: {json.dumps(data, ensure_ascii=False)[:200]}")
            read = (t0 + t1) / 2.0
            pos = float(data.get("position_ms") or 0)
            pos = max(0.0, pos + (time.time() - read) * 1000.0)
            body: dict[str, Any] = {"items": items, "index": idx, "position_ms": int(pos)}
            for k in ("mode", "drift", "list", "playlist_id"):
                if data.get(k) is not None:
                    body[k] = data[k]
            if data.get("playlist_id") is not None:
                body["session_ms"] = int(time.time() * 1000)

            if dry:
                self._event(f"[dry-run] 将接力 {src['name']}→{dst['name']}（position≈{int(pos)}ms）")
                self._cooldown_until = time.monotonic() + 15.0
                return True

            await self._web("POST", f"/api/devices/{dst['speaker_id']}/handoff", body)
            run_id = data.get("run_id")
            paused = False
            try:
                if run_id is not None:
                    await self._web(
                        "POST", f"/api/devices/{src['speaker_id']}/handoff/pause", {"run_id": run_id}
                    )
                else:
                    await self._web(
                        "POST", f"/api/devices/{src['speaker_id']}/control", {"action": "pause"}
                    )
                paused = True
            except Exception as err:  # noqa: BLE001
                self._event(f"目标已接手，但暂停源失败: {err}", logging.WARNING)
                if run_id is not None:
                    self._pending_pause = (src["speaker_id"], run_id)
                    self._pending_pause_at = time.monotonic()
            self._cooldown_until = time.monotonic() + self.cooldown
            self._event(
                f"已接力 {src['name']}→{dst['name']}（position≈{int(pos)}ms，"
                f"后台暂停{'成功' if paused else '待补发'}）"
            )
            return True

    # -------------------------------------------------------------- 主循环
    async def _tick(self) -> None:
        self._update_rooms()
        now = time.monotonic()

        # 暂停源失败时补发
        if self._pending_pause is not None and now - self._pending_pause_at >= 2.0:
            self._pending_pause_at = now
            sid, run_id = self._pending_pause
            try:
                await self._web("POST", f"/api/devices/{sid}/handoff/pause", {"run_id": run_id})
                self._pending_pause = None
                self._event("源音箱暂停补发成功")
            except Exception as err:  # noqa: BLE001
                self._warn_once("re_pause", f"补发暂停失败: {err}", gap=30.0)

        if not self.enabled:
            return
        token = self._tfha_token()
        if not token:
            self._warn_once("no_token", "没找到 trackferry 集成的 HA 令牌，等它加载")
            return
        speakers = await self._get_speakers(token)
        if speakers is None:
            return
        by_id = {s.get("speaker_id"): s for s in speakers if isinstance(s, dict)}
        playing: list[tuple[str, dict[str, Any]]] = []
        for key, cfg in self.rooms.items():
            s = by_id.get(cfg["speaker_id"])
            if s and s.get("state") == "playing" and s.get("source_kind") == "trackferry":
                playing.append((key, s))

        # 单流收敛：多路同时播放持续 self.multi_play_grace 秒 → 只保留一路
        if len(playing) > 1:
            if self._multi_since is None:
                self._multi_since = now
            elif now - self._multi_since >= self.multi_play_grace:
                keep = self._pick_keep(playing)
                await self._pause_others(playing, {keep})
                self._event(f"单流收敛：保留 {self.rooms[keep]['name']}，暂停其余房间")
                playing = [(keep, by_id[self.rooms[keep]["speaker_id"]])]
                self._multi_since = None
        else:
            self._multi_since = None

        if now < self._cooldown_until:
            return

        # 用户位置：只在「换到另一个房间」时触发接力
        dst, dst_since = self._find_destination(now)
        if dst is None or dst_since is None:
            return
        prev = self._last_dst
        if prev is None:
            # 启动/重启后的第一次只记录位置，不误切
            self._last_dst, self._last_dst_since = dst, dst_since
            return
        moved = dst != prev and (
            self._occ.get(prev) is False
            or (self._last_dst_since is not None and dst_since > self._last_dst_since + 1.0)
        )
        if not moved:
            return
        self._last_dst, self._last_dst_since = dst, dst_since

        if not playing:
            return
        # 优先接力「上一所在房间」正在播的那一路，否则取 play_id 最新的一路
        src = next((k for k, _ in playing if k == prev), None)
        if src is None:
            src = max(playing, key=lambda ks: (ks[1].get("play_id") or -1))[0]
        if src == dst:
            await self._pause_others(playing, {dst})
            return
        self._event(
            f"判定：{self.rooms[prev]['name']}→{self.rooms[dst]['name']}（取源 {self.rooms[src]['name']}）→ 接力"
        )
        try:
            await self.do_handoff(src, dst)
        except Exception as err:  # noqa: BLE001
            self._cooldown_until = time.monotonic() + 8.0
            self._last_error = str(err)
            self._event(f"接力失败: {err}", logging.WARNING)
            return
        # 源之外的其他在播房间一并停掉，确保全屋只剩一路
        await self._pause_others([(k, s) for k, s in playing if k not in (src, dst)], set())

    async def _run(self) -> None:
        _LOGGER.info(
            "music_follow: 启动 enabled=%s dry_run=%s url=%s", self.enabled, self.dry_run, self.tf_url
        )
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                import traceback as _tb

                tb = _tb.format_exc().strip().splitlines()
                where = " | ".join(x.strip() for x in tb[-4:-1])
                self._warn_once(
                    "tick_err", f"tick 出错: {type(err).__name__}: {err} @ {where}", gap=30.0
                )
            await asyncio.sleep(self.interval)

    async def async_start(self) -> None:
        self._session = aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            timeout=aiohttp.ClientTimeout(total=12),
        )
        self._outage_monitor = OutageMonitor(
            self.hass, self.tf_url, self.password,
            lambda level, fmt, *args: getattr(_LOGGER, level)(fmt, *args),
        )
        creator = getattr(self.hass, "async_create_background_task", None)
        if creator is not None:
            self._task = creator(self._run(), "music_follow")
        else:  # pragma: no cover
            self._task = self.hass.async_create_task(self._run())
        self._outage_monitor.start()

        async def _stop(_event: Any) -> None:
            await self.async_stop()

        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop)

    async def async_stop(self) -> None:
        """停止后台任务与会话（UI 重载/卸载时调用，幂等）。"""
        om = getattr(self, "_outage_monitor", None)
        if om is not None:
            await om.stop()
            self._outage_monitor = None
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    # ------------------------------------------------------------ 状态/服务
    def status_dict(self) -> dict[str, Any]:
        now = time.monotonic()
        rooms: dict[str, Any] = {}
        for key, cfg in self.rooms.items():
            o = self._occ.get(key)
            osc = self._occ_since.get(key)
            esc = self._empty_since.get(key)
            rooms[key] = {
                "name": cfg["name"],
                "occupied": o,
                "occupied_for_s": round(now - osc, 1) if (o and osc is not None) else None,
                "empty_for_s": round(now - esc, 1) if (o is False and esc is not None) else None,
                "dwell": cfg.get("dwell", 25),
            }
        _data = self.hass.data.get(DOMAIN)
        return {
            "version": VERSION,
            "config_source": _data.get("source") if isinstance(_data, dict) else None,
            "tf_url": self.tf_url,
            "room_count": len(self.rooms),
            "outage_log": str(getattr(self, "_outage_monitor", None).path)
            if getattr(self, "_outage_monitor", None) else None,
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "last_dst": self.rooms[self._last_dst]["name"] if self._last_dst in self.rooms else None,
            "fast": {
                "enabled": self.fast_enabled,
                "dwell": self.fast_dwell_default,
                "slow_dwell": self.fast_dwell_slow,
                "min_src_stay": self.fast_min_src_stay,
                "max_target_age": self.fast_max_target_age,
            },
            "cooldown_remaining_s": round(max(0.0, self._cooldown_until - now), 1),
            "pending_pause": self._pending_pause is not None,
            "last_error": self._last_error,
            "rooms": rooms,
            "events": [f"{t} {msg}" for t, msg in self._events],
        }


async def async_probe_devices(
    tf_url: str, password: str
) -> tuple[list[dict[str, Any]], str | None]:
    """登录 TrackFerry 并扫描音箱列表；供配置流程和「重新扫描」服务复用。

    返回 (devices, error_key)；error_key 为 None 表示成功。
    """
    url = str(tf_url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        return [], "invalid_url"
    try:
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as sess:
            async with sess.post(
                url + "/api/login",
                json={"password": password, "remember": True},
                headers={"X-Requested-With": "trackferry"},
            ) as resp:
                if resp.status != 200:
                    return [], "invalid_auth"
            async with sess.get(
                url + "/api/devices",
                headers={"X-Requested-With": "trackferry"},
            ) as resp:
                if resp.status != 200:
                    return [], "cannot_connect"
                data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError, OSError):
        return [], "cannot_connect"
    devs = data.get("devices") if isinstance(data, dict) else None
    return (devs if isinstance(devs, list) else []), None


def conf_from_entry(entry: ConfigEntry) -> dict[str, Any]:
    """合并 config entry 的 data 与 options（options 优先）。"""
    conf: dict[str, Any] = {}
    conf.update(entry.data or {})
    conf.update(entry.options or {})
    return conf


def _get_mgr(hass: HomeAssistant) -> MusicFollow | None:
    data = hass.data.get(DOMAIN)
    if isinstance(data, dict):
        return data.get("mgr")
    return None


async def _async_update_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """兼容旧版 configuration.yaml；一旦存在 UI 配置入口则完全交给 UI。"""
    if hass.config_entries.async_entries(DOMAIN):
        return True
    conf = config.get(DOMAIN)
    if not isinstance(conf, dict) or not conf:
        return True
    mgr = MusicFollow(hass, conf)
    await mgr.async_start()
    hass.data[DOMAIN] = {"mgr": mgr, "source": "yaml"}
    _async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """从 UI 配置入口启动；切换时先停掉旧版 YAML 实例，避免双实例。"""
    old = hass.data.get(DOMAIN)
    if isinstance(old, dict) and old.get("source") == "yaml":
        await old["mgr"].async_stop()
    mgr = MusicFollow(hass, conf_from_entry(entry))
    await mgr.async_start()
    hass.data[DOMAIN] = {
        "mgr": mgr,
        "source": "config_entry",
        "entry_id": entry.entry_id,
    }
    _async_register_services(hass)
    entry.async_on_unload(entry.add_update_listener(_async_update_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data = hass.data.get(DOMAIN)
    if isinstance(data, dict) and data.get("entry_id") == entry.entry_id:
        await data["mgr"].async_stop()
        hass.data.pop(DOMAIN, None)
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    """注册服务；回调每次动态取当前 mgr，UI 重载后无需重新注册。"""
    if hass.data.get("_music_follow_services_registered"):
        return
    hass.data["_music_follow_services_registered"] = True

    async def svc_enable(call: ServiceCall) -> None:
        mgr = _get_mgr(hass)
        if mgr:
            mgr.enabled = True
            mgr._event("已启用")

    async def svc_disable(call: ServiceCall) -> None:
        mgr = _get_mgr(hass)
        if mgr:
            mgr.enabled = False
            mgr._event("已禁用")

    async def svc_set_dry_run(call: ServiceCall) -> None:
        mgr = _get_mgr(hass)
        if mgr:
            mgr.dry_run = bool(call.data.get("dry_run", True))
            mgr._event(f"dry_run={mgr.dry_run}")

    async def svc_reset(call: ServiceCall) -> None:
        mgr = _get_mgr(hass)
        if mgr:
            if call.data.get("clear_cooldown", True):
                mgr._cooldown_until = 0.0
            mgr._pending_pause = None
            mgr._event("状态已重置")

    async def svc_status(call: ServiceCall) -> dict[str, Any]:
        mgr = _get_mgr(hass)
        return mgr.status_dict() if mgr else {"error": "集成未运行"}

    async def svc_outages(call: ServiceCall) -> dict[str, Any]:
        mgr = _get_mgr(hass)
        om = getattr(mgr, "_outage_monitor", None)
        return om.summary() if om else {"error": "掉线记录器未运行"}

    async def svc_scan_speakers(call: ServiceCall) -> dict[str, Any]:
        mgr = _get_mgr(hass)
        if not mgr:
            return {"ok": False, "error": "集成未运行", "devices": []}
        devices, err = await async_probe_devices(mgr.tf_url, mgr.password)
        return {
            "ok": err is None,
            "error": err,
            "devices": [
                {
                    "speaker_id": d.get("device_id"),
                    "name": d.get("name") or d.get("alias") or "",
                    "mode": d.get("mode"),
                    "presence": d.get("presence"),
                    "takeover_allowed": bool(d.get("takeover_allowed")),
                    "hardware": d.get("hardware"),
                }
                for d in devices
            ],
        }

    async def svc_handoff(call: ServiceCall) -> dict[str, Any]:
        mgr = _get_mgr(hass)
        if not mgr:
            return {"ok": False, "error": "集成未运行"}
        src = str(call.data["source"])
        dst = str(call.data["target"])
        dry = call.data.get("dry_run")
        if src not in mgr.rooms or dst not in mgr.rooms:
            return {"ok": False, "error": f"房间参数不对: {src} -> {dst}", **mgr.status_dict()}
        try:
            ok = await mgr.do_handoff(
                src, dst, manual=True, dry_run=None if dry is None else bool(dry)
            )
            return {"ok": ok, "error": None, **mgr.status_dict()}
        except Exception as err:  # noqa: BLE001
            mgr._last_error = str(err)
            mgr._event(f"手动 handoff 失败: {err}", logging.WARNING)
            return {"ok": False, "error": str(err), **mgr.status_dict()}

    hass.services.async_register(DOMAIN, "enable", svc_enable)
    hass.services.async_register(DOMAIN, "disable", svc_disable)
    hass.services.async_register(
        DOMAIN, "set_dry_run", svc_set_dry_run,
        schema=vol.Schema({vol.Optional("dry_run", default=True): bool}),
    )
    hass.services.async_register(
        DOMAIN, "reset", svc_reset,
        schema=vol.Schema({vol.Optional("clear_cooldown", default=True): bool}),
    )
    hass.services.async_register(
        DOMAIN, "status", svc_status, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register(
        DOMAIN, "outages", svc_outages, supports_response=SupportsResponse.ONLY
    )
    hass.services.async_register(
        DOMAIN, "scan_speakers", svc_scan_speakers,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN, "handoff", svc_handoff,
        supports_response=SupportsResponse.OPTIONAL,
    )
