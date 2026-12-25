"""Music Follow 的 Home Assistant UI 配置流程与选项流程。

安装流程：
  1. 填写 TrackFerry 地址 + 管理密码，登录并自动扫描音箱列表
  2. 勾选要参与接力的音箱（也可手动填音箱 ID），逐台设置房间名 / 人在传感器 / 参数
  3. 设置全局节奏参数（快路径、冷却、单流收敛等）

安装后在集成「配置」中可重新扫描音箱、增删房间、调整全部参数，即时生效。
"""
from __future__ import annotations

import re
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from . import DEFAULT_PARAMS, DOMAIN, TF_URL_DEFAULT, async_probe_devices, conf_from_entry


def _slug(name: str) -> str:
    """把音箱名转成简短的房间 key（保留中文，去掉空格和特殊符号）。"""
    s = re.sub(r"[\s\-_/\\.()（）·]+", "", str(name or "")).strip()
    return s or "room"


class _SharedSteps:
    """ConfigFlow 与 OptionsFlow 共用的步骤实现。"""

    _draft: dict[str, Any]
    _discovered: dict[str, dict[str, Any]]
    _selected: list[str]
    _idx: int
    _existing_rooms: dict[str, Any]
    _existing_params: dict[str, Any]

    def _init_draft(self, base: dict[str, Any] | None = None) -> None:
        src = base or {}
        self._draft = {
            "tf_url": str(src.get("tf_url") or TF_URL_DEFAULT),
            "password": str(src.get("password") or ""),
            "rooms": dict(src.get("rooms") or {}),
        }
        self._existing_rooms = dict(src.get("rooms") or {})
        self._existing_params = {
            k: src.get(k, DEFAULT_PARAMS[k]) for k in DEFAULT_PARAMS
        }
        self._draft.update(self._existing_params)
        self._selected = []
        self._idx = 0

    def _speaker_options(self) -> list[selector.SelectOptionDict]:
        opts: list[selector.SelectOptionDict] = []
        for sid, dev in self._discovered.items():
            name = dev.get("alias") or dev.get("name") or sid[:8]
            mode = dev.get("mode") or "off"
            state = "接管中" if mode == "takeover" else "未接管"
            hw = dev.get("hardware") or ""
            label = f"{name}（{hw} · {state}）" if hw else f"{name}（{state}）"
            opts.append(selector.SelectOptionDict(value=sid, label=label))
        return opts

    async def _async_probe(self, tf_url: str, password: str) -> str | None:
        devices, err = await async_probe_devices(tf_url, password)
        if err is None:
            self._discovered = {
                str(d["device_id"]): d for d in devices if d.get("device_id")
            }
        return err

    async def _async_next_room(self):
        if self._idx >= len(self._selected):
            return await self.async_step_timing()
        return await self.async_step_room_detail()

    # ------------------------------------------------------- 选择音箱
    async def async_step_rooms(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = [str(x) for x in (user_input.get("speakers") or [])]
            manual = str(user_input.get("manual_speakers") or "")
            for raw in re.split(r"[,，\s]+", manual.strip()):
                if raw and raw not in chosen:
                    chosen.append(raw)
                    self._discovered.setdefault(
                        raw, {"device_id": raw, "name": raw[:8], "mode": "takeover"}
                    )
            if not chosen:
                errors["base"] = "no_speakers"
            else:
                self._selected = chosen
                self._idx = 0
                self._draft["rooms"] = {}
                return await self._async_next_room()

        current = [
            str(v.get("speaker_id"))
            for v in (self._draft.get("rooms") or {}).values()
            if v.get("speaker_id")
        ]
        current = [sid for sid in current if sid in self._discovered]
        return self.async_show_form(
            step_id="rooms",
            data_schema=vol.Schema({
                vol.Required("speakers", default=current): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=self._speaker_options(),
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional("manual_speakers"): str,
            }),
            errors=errors,
            description_placeholders={"count": str(len(self._discovered))},
        )

    # ------------------------------------------------------- 单台音箱参数
    async def async_step_room_detail(self, user_input: dict[str, Any] | None = None):
        sid = self._selected[self._idx]
        dev = self._discovered.get(sid, {})
        existing = next(
            (v for v in self._existing_rooms.values() if v.get("speaker_id") == sid),
            {},
        )
        name_default = str(
            existing.get("name") or dev.get("alias") or dev.get("name") or sid[:8]
        )
        key_default = str(existing.get("key") or _slug(name_default))
        slow_default = existing.get("slow")
        if slow_default is None:
            slow_default = any(w in name_default for w in ("厨房", "卫", "浴室", "厕所"))

        errors: dict[str, str] = {}
        if user_input is not None:
            key = str(user_input["key"]).strip()
            if not key:
                errors["key"] = "invalid_key"
            elif key in self._draft["rooms"]:
                errors["key"] = "duplicate_key"
            elif not user_input.get("presence"):
                errors["presence"] = "no_presence"
            else:
                self._draft["rooms"][key] = {
                    "name": str(user_input["name"]).strip() or key,
                    "speaker_id": sid,
                    "presence": [str(e) for e in user_input["presence"]],
                    "dwell": float(user_input["dwell"]),
                    "empty_delay": float(user_input["empty_delay"]),
                    "slow": bool(user_input["slow"]),
                }
                self._idx += 1
                return await self._async_next_room()

        return self.async_show_form(
            step_id="room_detail",
            data_schema=vol.Schema({
                vol.Required("key", default=key_default): str,
                vol.Required("name", default=name_default): str,
                vol.Required(
                    "presence", default=list(existing.get("presence") or [])
                ): selector.EntitySelector(selector.EntitySelectorConfig(multiple=True)),
                vol.Required(
                    "dwell",
                    default=float(
                        existing.get("dwell", 40 if slow_default else 25)
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=1, max=600)),
                vol.Required(
                    "empty_delay", default=float(existing.get("empty_delay", 0))
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=900)),
                vol.Required("slow", default=bool(slow_default)): bool,
            }),
            errors=errors,
            description_placeholders={
                "speaker": name_default,
                "index": str(self._idx + 1),
                "total": str(len(self._selected)),
            },
        )

    # ------------------------------------------------------- 全局节奏参数
    async def async_step_timing(self, user_input: dict[str, Any] | None = None):
        base = self._existing_params
        if user_input is not None:
            self._draft.update(user_input)
            return await self._async_finish()

        return self.async_show_form(
            step_id="timing",
            data_schema=vol.Schema({
                vol.Required("enabled", default=bool(base["enabled"])): bool,
                vol.Required("dry_run", default=bool(base["dry_run"])): bool,
                vol.Required("interval", default=float(base["interval"])): vol.All(
                    vol.Coerce(float), vol.Range(min=0.2, max=30)
                ),
                vol.Required("fast_enabled", default=bool(base["fast_enabled"])): bool,
                vol.Required(
                    "fast_dwell_default", default=float(base["fast_dwell_default"])
                ): vol.All(vol.Coerce(float), vol.Range(min=1, max=120)),
                vol.Required(
                    "fast_dwell_slow", default=float(base["fast_dwell_slow"])
                ): vol.All(vol.Coerce(float), vol.Range(min=1, max=120)),
                vol.Required(
                    "fast_min_src_stay", default=float(base["fast_min_src_stay"])
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=600)),
                vol.Required(
                    "fast_min_gap", default=float(base["fast_min_gap"])
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=120)),
                vol.Required(
                    "fast_max_target_age", default=float(base["fast_max_target_age"])
                ): vol.All(vol.Coerce(float), vol.Range(min=5, max=600)),
                vol.Required("cooldown", default=float(base["cooldown"])): vol.All(
                    vol.Coerce(float), vol.Range(min=0, max=300)
                ),
                vol.Required(
                    "multi_play_grace", default=float(base["multi_play_grace"])
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=60)),
                vol.Required(
                    "src_min_empty", default=float(base["src_min_empty"])
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=300)),
                vol.Required(
                    "target_window", default=float(base["target_window"])
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=600)),
                vol.Required(
                    "max_target_age", default=float(base["max_target_age"])
                ): vol.All(vol.Coerce(float), vol.Range(min=5, max=900)),
            }),
        )


class MusicFollowConfigFlow(_SharedSteps, config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            tf_url = str(user_input["tf_url"]).strip().rstrip("/")
            password = str(user_input["password"])
            err = await self._async_probe(tf_url, password)
            if err:
                errors["base"] = err
            else:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                self._init_draft({"tf_url": tf_url, "password": password})
                return await self.async_step_rooms()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required("tf_url", default=TF_URL_DEFAULT): str,
                vol.Required("password"): str,
            }),
            errors=errors,
        )

    async def _async_finish(self):
        return self.async_create_entry(title="Music Follow 音乐跟人走", data=self._draft)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry=None):
        return MusicFollowOptionsFlow()


class MusicFollowOptionsFlow(_SharedSteps, config_entries.OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        conf = conf_from_entry(self.config_entry)
        self._init_draft(conf)
        err = await self._async_probe(conf.get("tf_url", ""), conf.get("password", ""))
        if err:
            return await self.async_step_connection()
        return self.async_show_menu(
            step_id="init",
            menu_options=["rooms", "timing", "connection"],
        )

    async def async_step_connection(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            tf_url = str(user_input["tf_url"]).strip().rstrip("/")
            password = str(user_input["password"])
            err = await self._async_probe(tf_url, password)
            if err:
                errors["base"] = err
            else:
                self._draft["tf_url"] = tf_url
                self._draft["password"] = password
                return await self._async_finish()
        return self.async_show_form(
            step_id="connection",
            data_schema=vol.Schema({
                vol.Required("tf_url", default=self._draft["tf_url"]): str,
                vol.Required("password", default=self._draft["password"]): str,
            }),
            errors=errors,
        )

    async def _async_finish(self):
        # async_create_entry 会更新 entry.options，触发 __init__.py 的 update listener 自动重载
        return self.async_create_entry(title="", data=dict(self._draft))
