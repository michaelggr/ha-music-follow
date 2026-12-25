"""TrackFerry 音箱控制通道断线/恢复时间记录器（旁路，常驻）。

只读取 TrackFerry 管理日志 /api/logs，把「音箱 读不到状态」按音箱合并成
断线区间，永久追加到 /config/music_follow/outages.jsonl（JSONL，一行一事件）。
不改动接力逻辑，也不影响音乐播放。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp

_POLL = 30.0           # 采样间隔（秒）
_RECOVER_AFTER = 90.0  # 距最后一次失败超过 90 秒无新失败，视为恢复
_FAIL_TOPIC = "音箱"
_FAIL_WORDS = ("读不到状态", "小米没有送达", "没有送达")


def _parse_ts(text: str) -> float:
    try:
        return datetime.fromisoformat(text).timestamp()
    except Exception:
        return time.time()


def _now_str() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class OutageMonitor:
    def __init__(self, hass: Any, tf_url: str, admin_pass: str, log: Any) -> None:
        self.hass = hass
        self.tf_url = tf_url.rstrip("/")
        self.admin_pass = admin_pass
        self.log = log
        self.path = Path(hass.config.path("music_follow")) / "outages.jsonl"
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task | None = None
        self._cookie: str | None = None
        self._seen: set[int] = set()
        self._active: dict[str, dict[str, Any]] = {}
        self._load()

    # ------------------------------------------------------------ 档案读写
    def _load(self) -> None:
        """启动时回放档案：恢复已见 seq 和当前未结束的断线态，避免重启重复记录。"""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                return
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("seq") is not None:
                    self._seen.add(int(ev["seq"]))
                spk = ev.get("speaker")
                if not spk:
                    continue
                if ev.get("type") == "start":
                    ts = ev.get("ts") or _parse_ts(ev.get("time", ""))
                    self._active[spk] = {
                        "first": ev.get("time", ""), "first_ts": ts,
                        "last": ev.get("time", ""), "last_ts": ts,
                        "count": 1, "reason": ev.get("reason", ""),
                    }
                elif ev.get("type") == "update":
                    a = self._active.get(spk)
                    if a:
                        a["last"] = ev.get("time", a["last"])
                        a["last_ts"] = ev.get("ts") or _parse_ts(ev.get("time", ""))
                        a["count"] = max(a["count"], int(ev.get("count", 1)))
                        if ev.get("reason"):
                            a["reason"] = ev["reason"]
                elif ev.get("type") == "end":
                    self._active.pop(spk, None)
        except Exception as err:
            self.log("warning", "掉线记录读取失败：%s", err)

    def _append(self, event: dict[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except Exception as err:
            self.log("error", "掉线记录写入失败：%s", err)

    # ------------------------------------------------------------ 采样
    async def _login(self) -> bool:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=False)
        try:
            async with self._session.post(
                self.tf_url + "/api/login",
                json={"password": self.admin_pass},
                headers={"X-Requested-With": "trackferry"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200:
                    cookies = r.headers.getall("Set-Cookie", [])
                    self._cookie = "; ".join(c.split(";")[0] for c in cookies) or None
                    return True
        except Exception as err:
            self.log("debug", "掉线记录登录失败：%s", err)
        return False

    async def _sample(self) -> None:
        if not await self._login():
            return
        headers: dict[str, str] = {"X-Requested-With": "trackferry"}
        if self._cookie:
            headers["Cookie"] = self._cookie
        try:
            async with self._session.get(
                self.tf_url + "/api/logs?limit=1000",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                if r.status != 200:
                    return
                data = await r.json()
        except Exception as err:
            self.log("debug", "掉线记录拉取日志失败：%s", err)
            return

        entries = data.get("entries") or []
        now = time.time()
        hits: list[tuple[int, str, str, str]] = []
        for e in reversed(entries):  # 按时间顺序处理
            try:
                seq = int(e.get("seq", 0))
            except (TypeError, ValueError):
                continue
            if not seq or seq in self._seen:
                continue
            self._seen.add(seq)
            # 首次启动只回放最近 2 小时，避免把几天前的旧日志算成一次超长断线
            if _parse_ts(str(e.get("time", ""))) < now - 7200:
                continue
            msg = str(e.get("message", ""))
            attrs = e.get("attrs") or {}
            reason = str(attrs.get("原因") or "")
            speaker = attrs.get("音箱")
            if not speaker:
                continue
            if e.get("topic") == _FAIL_TOPIC and any(w in msg or w in reason for w in _FAIL_WORDS):
                hits.append((seq, str(e.get("time", "")), str(speaker), reason))

        for seq, ts, speaker, reason in hits:
            ev_ts = _parse_ts(ts)
            a = self._active.get(speaker)
            if a is None:
                self._append({
                    "type": "start", "speaker": speaker, "time": ts, "ts": ev_ts,
                    "seq": seq, "reason": reason, "logged_at": _now_str(),
                })
                self._active[speaker] = {
                    "first": ts, "first_ts": ev_ts, "last": ts, "last_ts": ev_ts,
                    "count": 1, "reason": reason,
                }
                self.log("info", "音箱掉线开始：%s %s（%s）", speaker, ts[11:19], reason)
            else:
                a["last"], a["last_ts"] = ts, ev_ts
                a["count"] += 1
                if reason:
                    a["reason"] = reason
                self._append({
                    "type": "update", "speaker": speaker, "time": ts,
                    "ts": ev_ts, "seq": seq, "count": a["count"],
                })

        # 超过 90 秒无新失败 -> 记恢复
        for speaker, a in list(self._active.items()):
            if now - a["last_ts"] > _RECOVER_AFTER:
                dur = max(0, int(now - a["first_ts"]))
                span = max(0, int(a["last_ts"] - a["first_ts"]))
                self._append({
                    "type": "end", "speaker": speaker, "time": a["last"],
                    "first": a["first"], "last": a["last"],
                    "duration_sec": span, "span_sec": span,
                    "detected_at": _now_str(),
                    "fail_count": a["count"], "reason": a["reason"],
                    "note": "距最后一次失败超过 90 秒无新失败，恢复时间为推断",
                })
                self.log("info", "音箱掉线恢复：%s 首末失败跨度 %d分%d秒，失败 %d 次",
                         speaker, span // 60, span % 60, a["count"])
                del self._active[speaker]

    async def _loop(self) -> None:
        while True:
            try:
                await self._sample()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self.log("warning", "掉线记录异常：%s", err)
            await asyncio.sleep(_POLL)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._session is not None:
            await self._session.close()

    def summary(self) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        events.append(json.loads(line))
                    except Exception:
                        pass
        stats: dict[str, dict[str, int]] = {}
        for ev in events:
            if ev.get("type") == "end":
                s = stats.setdefault(ev["speaker"], {"outages": 0, "total_sec": 0, "fail_count": 0})
                s["outages"] += 1
                s["total_sec"] += int(ev.get("duration_sec", 0))
                s["fail_count"] += int(ev.get("fail_count", 0))
        return {
            "file": str(self.path),
            "active": {
                k: {"since": v["first"], "last": v["last"], "fail_count": v["count"]}
                for k, v in self._active.items()
            },
            "stats": stats,
            "recent": [e for e in events if e.get("type") in ("start", "end")][-40:],
            "total_events": len(events),
        }
