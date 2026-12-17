"""Local LAN proxy with embedded MQTT broker and HTTP bootstrap service.

The gateway normally connects to the vendor cloud (api.iwarm.com and Aliyun MQTT).
With this module enabled, the router redirects gateway ports 80/1883 to HA:
- HTTP bootstrap: forwards cloud endpoints (or synthesizes locally when offline)
  and rewrites mqttInfo to point to HA;
- MQTT: accepts the gateway locally, updates HA entities from reports, sends
  local control commands, and mirrors traffic to the cloud broker when enabled.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import socket
import time
from collections import deque
from typing import Any, Callable
from urllib.parse import parse_qs

import aiohttp
from aiohttp import web

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CLOUD_API_FALLBACK_IP,
    CLOUD_API_HOST,
    CONF_LOCAL_HOST,
    CONF_LOCAL_HTTP_PORT,
    CONF_LOCAL_MQTT_PORT,
    CONF_LOCAL_PRODUCT_KEY,
    MODE_CLOUD_ONLY,
    MODE_LOCAL_FIRST,
    MODE_LOCAL_ONLY,
    resolve_local_mode,
    DEFAULT_LOCAL_HTTP_PORT,
    DEFAULT_LOCAL_MQTT_PORT,
    LOGGER,
    XiaowoDevice,
    XiaowoExtBoiler,
    XiaowoThermostat,
)
from .dashboard import DASHBOARD_HTML as _DASHBOARD_HTML
from .dashboard import DASHBOARD_TRANSLATION_KEYS
from .i18n import localize

# ---------------------------------------------------------------------------
# Minimal MQTT 3.1.1 packet codec (only packets used by gateway/cloud)
# ---------------------------------------------------------------------------


def _encode_remaining_length(length: int) -> bytes:
    out = bytearray()
    while True:
        digit = length % 128
        length //= 128
        if length > 0:
            digit |= 0x80
        out.append(digit)
        if length == 0:
            break
    return bytes(out)


def _read_str(data: bytes, offset: int) -> tuple[str, int]:
    length = int.from_bytes(data[offset:offset + 2], "big")
    value = data[offset + 2:offset + 2 + length].decode("utf-8", "replace")
    return value, offset + 2 + length


def _parse_mqtt_packet(pkt: bytes) -> dict:
    b0 = pkt[0]
    ptype = b0 >> 4
    flags = b0 & 0x0F
    index = 1
    multiplier = 1
    remaining = 0
    while True:
        byte = pkt[index]
        index += 1
        remaining += (byte & 0x7F) * multiplier
        if not (byte & 0x80):
            break
        multiplier *= 128
    body = pkt[index:index + remaining]
    result: dict[str, Any] = {
        "type": ptype,
        "flags": flags,
        "raw": pkt,
        "body": body,
    }
    if ptype == 1:  # CONNECT
        offset = 0
        _proto, offset = _read_str(body, offset)
        if offset + 4 > len(body):
            raise ValueError("Incomplete CONNECT packet")
        offset += 1  # protocol level
        cflags = body[offset]
        offset += 1
        keepalive = int.from_bytes(body[offset:offset + 2], "big")
        offset += 2
        client_id, offset = _read_str(body, offset)
        result.update(client_id=client_id, keepalive=keepalive, cflags=cflags)
        if cflags & 0x04:  # will
            _will_topic, offset = _read_str(body, offset)
            _will_payload, offset = _read_str(body, offset)
        if cflags & 0x80:  # username
            username, offset = _read_str(body, offset)
            result["username"] = username
    elif ptype == 3:  # PUBLISH
        qos = (flags >> 1) & 0x03
        retain = bool(flags & 0x01)
        topic, offset = _read_str(body, 0)
        pid = None
        if qos > 0:
            pid = int.from_bytes(body[offset:offset + 2], "big")
            offset += 2
        result.update(topic=topic, qos=qos, retain=retain, pid=pid,
                      payload=body[offset:])
    elif ptype in (4, 5, 6, 7, 9, 11):  # PUBACK/PUBREC/PUBREL/PUBCOMP/SUBACK/UNSUBACK
        if len(body) >= 2:
            result["pid"] = int.from_bytes(body[:2], "big")
        if ptype == 9:
            result["codes"] = list(body[2:])
    elif ptype in (8, 10):  # SUBSCRIBE / UNSUBSCRIBE
        pid = int.from_bytes(body[:2], "big")
        offset = 2
        filters: list[tuple[str, int]] = []
        while offset + 2 <= len(body):
            topic_filter, offset = _read_str(body, offset)
            if ptype == 8:
                if offset >= len(body):
                    break
                qos = body[offset]
                offset += 1
            else:
                qos = 0
            filters.append((topic_filter, qos))
        result.update(pid=pid, filters=filters)
    elif ptype in (12, 13, 14):
        pass
    return result


def _extract_packet(buffer: bytearray) -> dict | None:
    """Extract one complete MQTT packet from the buffer, or None if incomplete."""
    if len(buffer) < 2:
        return None
    multiplier = 1
    remaining = 0
    index = 1
    while True:
        if index >= len(buffer):
            return None
        byte = buffer[index]
        index += 1
        remaining += (byte & 0x7F) * multiplier
        if not (byte & 0x80):
            break
        multiplier *= 128
        if multiplier > 128 ** 3:
            raise ValueError("Invalid MQTT remaining length")
    total = index + remaining
    if len(buffer) < total:
        return None
    pkt = bytes(buffer[:total])
    del buffer[:total]
    return _parse_mqtt_packet(pkt)


def _build_publish(topic: str, payload: bytes, qos: int = 0,
                   pid: int | None = None, retain: bool = False) -> bytes:
    body = bytearray()
    topic_bytes = topic.encode("utf-8")
    body += len(topic_bytes).to_bytes(2, "big") + topic_bytes
    if qos > 0:
        if pid is None:
            raise ValueError("QoS>0 requires a packet id")
        body += pid.to_bytes(2, "big")
    body += payload
    header = bytes([0x30 | (qos << 1) | (1 if retain else 0)])
    return header + _encode_remaining_length(len(body)) + bytes(body)


def _build_puback(pid: int) -> bytes:
    return b"\x40\x02" + pid.to_bytes(2, "big")


def _build_suback(pid: int, codes: list[int]) -> bytes:
    body = pid.to_bytes(2, "big") + bytes(codes)
    return b"\x90" + _encode_remaining_length(len(body)) + body


# ---------------------------------------------------------------------------
# Local data merge and conversion helpers
# ---------------------------------------------------------------------------


def _deep_merge(base: Any, patch: Any) -> Any:
    if isinstance(base, dict) and isinstance(patch, dict):
        result = dict(base)
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(result.get(key), dict):
                result[key] = _deep_merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result
    return copy.deepcopy(patch)


def merge_local_snapshot(existing: dict | None, patch: dict) -> dict:
    """Merge gateway reports recursively; thermostat lists merge by thermostat_id."""
    result = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    patch_copy = copy.deepcopy(patch) if isinstance(patch, dict) else {}
    thermostats = patch_copy.pop("thermostats", None)
    result = _deep_merge(result, patch_copy)
    if isinstance(thermostats, list):
        current = result.get("thermostats")
        if not isinstance(current, list):
            current = []
        by_id: dict[Any, dict] = {}
        order: list[Any] = []
        for item in current:
            if not isinstance(item, dict):
                continue
            tid = item.get("thermostat_id")
            if tid not in by_id:
                order.append(tid)
                by_id[tid] = copy.deepcopy(item)
            else:
                by_id[tid] = _deep_merge(by_id[tid], item)
        for item in thermostats:
            if not isinstance(item, dict):
                continue
            tid = item.get("thermostat_id")
            if tid not in by_id:
                order.append(tid)
                by_id[tid] = {}
            by_id[tid] = _deep_merge(by_id[tid], item)
        result["thermostats"] = [by_id[tid] for tid in order]
    return result


_THERMOSTAT_LOCAL_FIELDS = (
    "work_mode",
    "trg_temp",
    "trg_temp_home",
    "trg_temp_leave",
    "trg_temp_sleep",
    "room_temp",
)

_EXT_BOILER_LOCAL_FIELDS = (
    "ch_enable",
    "dhw_enable",
    "ch_setpoint",
    "dhw_setpoint",
    "ch_water_temp",
    "dhw_water_temp",
    "flame",
)


def _normalize_error_code(value: Any) -> Any:
    if isinstance(value, list):
        if not value:
            return None
        return ",".join(str(item) for item in value)
    return value


def translate_local_to_cloud_item(gateway_id: int, local_data: dict,
                                  base_item: dict | None = None) -> dict:
    """Convert local gateway reports to the cloud device/info structure."""
    item = copy.deepcopy(base_item) if isinstance(base_item, dict) else {}
    item["gateway_id"] = gateway_id

    local_thermostats = local_data.get("thermostats")
    if isinstance(local_thermostats, list) and local_thermostats:
        cloud_thermostats = item.get("thermostats")
        if not isinstance(cloud_thermostats, list):
            cloud_thermostats = []
        by_id: dict[Any, dict] = {}
        order: list[Any] = []
        for thermostat in cloud_thermostats:
            if not isinstance(thermostat, dict):
                continue
            tid = thermostat.get("thermostat_id")
            if tid not in by_id:
                order.append(tid)
                by_id[tid] = copy.deepcopy(thermostat)
            else:
                by_id[tid] = _deep_merge(by_id[tid], thermostat)
        for local_t in local_thermostats:
            if not isinstance(local_t, dict):
                continue
            tid = local_t.get("thermostat_id")
            cloud_t = by_id.get(tid, {"thermostat_id": tid})
            for field in _THERMOSTAT_LOCAL_FIELDS:
                if field in local_t and local_t[field] is not None:
                    cloud_t[field] = local_t[field]
            if "online" in local_t:
                cloud_t["thermostat_online"] = local_t["online"]
            by_id[tid] = cloud_t
            if tid not in order:
                order.append(tid)
        item["thermostats"] = [by_id[tid] for tid in order]

    local_ext = local_data.get("ext")
    if isinstance(local_ext, dict):
        cloud_ext = item.get("extBoiler")
        if not isinstance(cloud_ext, dict):
            cloud_ext = {}
        else:
            cloud_ext = copy.deepcopy(cloud_ext)
        if "auto_ctrl" in local_ext:
            cloud_ext["ext_auto_ctrl"] = local_ext["auto_ctrl"]
        connect_flags = [local_ext[key] for key in
                         ("ot_connect_dev", "rs485_connect_dev", "ebus_connect_dev")
                         if key in local_ext]
        if connect_flags:
            cloud_ext["ext_boiler_online"] = any(bool(value) for value in connect_flags)
        local_boiler = local_ext.get("boiler")
        if isinstance(local_boiler, dict):
            for field in _EXT_BOILER_LOCAL_FIELDS:
                if field in local_boiler and local_boiler[field] is not None:
                    cloud_ext[field] = local_boiler[field]
            if "error_code" in local_boiler:
                cloud_ext["error_code"] = _normalize_error_code(local_boiler["error_code"])
        item["extBoiler"] = cloud_ext
    return item


def build_control_payload(device: XiaowoDevice, option_key: int,
                          option_value: Any) -> dict | None:
    """Build a gateway method=update payload, or None when unsupported."""
    timestamp = int(time.time())
    try:
        gateway_id = int(device.gateway_id)
    except (TypeError, ValueError):
        gateway_id = device.gateway_id

    if isinstance(device, XiaowoThermostat):
        field = {
            14: "trg_temp_leave",
            15: "trg_temp_home",
            16: "trg_temp_sleep",
            17: "work_mode",
        }.get(option_key)
        if field is None:
            return None
        return {
            "gateway_id": gateway_id,
            "timestamp": timestamp,
            "thermostats": [{
                "thermostat_id": device.thermostat_id,
                field: int(option_value),
            }],
        }

    if isinstance(device, XiaowoExtBoiler):
        if option_key == 157:
            return {
                "gateway_id": gateway_id,
                "timestamp": timestamp,
                "ext": {"auto_ctrl": int(bool(option_value))},
            }
        field = {
            160: "ch_enable",
            161: "dhw_enable",
            162: "ch_setpoint",
            163: "dhw_setpoint",
        }.get(option_key)
        if field is None:
            return None
        if option_key in (160, 161):
            value = int(bool(option_value))
        else:
            value = int(option_value)
        return {
            "gateway_id": gateway_id,
            "timestamp": timestamp,
            "ext": {"boiler": {field: value}},
        }
    return None


# ---------------------------------------------------------------------------
# MQTT proxy
# ---------------------------------------------------------------------------


class _CloudUpstream:
    """Cloud broker mirror connection per gateway with automatic reconnect."""

    def __init__(self, session: "_GatewaySession", host: str, port: int):
        self.session = session
        self.host = host
        self.port = port
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.connected = False
        self.closed = False
        self.task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())

    async def stop(self):
        self.closed = True
        if self.task is not None and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_conn()

    async def _close_conn(self):
        self.connected = False
        writer = self.writer
        self.reader = None
        self.writer = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _send_raw(self, data: bytes):
        if self.writer is None:
            raise ConnectionError("Cloud connection is not available")
        async with self._write_lock:
            self.writer.write(data)
            await self.writer.drain()

    async def forward_raw(self, data: bytes) -> bool:
        if not self.connected:
            return False
        try:
            await self._send_raw(data)
            return True
        except Exception as err:
            LOGGER.debug("Failed to forward to cloud MQTT: %s", err)
            self.connected = False
            writer = self.writer
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            return False

    async def _run(self):
        delay = 3
        while not self.closed and not self.session._cleaned:
            try:
                await self._connect_once()
                delay = 3
            except asyncio.CancelledError:
                raise
            except Exception as err:
                LOGGER.debug("Local MQTT proxy failed to connect cloud (gateway %s): %s",
                             self.session.gateway_id, err)
            await self._close_conn()
            if self.closed or self.session._cleaned:
                break
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            delay = min(delay * 2, 60)

    async def _connect_once(self):
        if not self.session.connect_raw:
            return
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=5)
        await self._send_raw(self.session.connect_raw)

        buffer = bytearray()
        last_ping = time.monotonic()
        while not self.closed and not self.session._cleaned:
            try:
                data = await asyncio.wait_for(self.reader.read(4096), timeout=20)
            except asyncio.TimeoutError:
                if time.monotonic() - last_ping >= 50:
                    await self._send_raw(b"\xc0\x00")  # PINGREQ
                    last_ping = time.monotonic()
                continue
            if not data:
                raise ConnectionError("Cloud MQTT connection closed")
            buffer.extend(data)
            while True:
                pkt = _extract_packet(buffer)
                if pkt is None:
                    break
                ptype = pkt["type"]
                if ptype == 2:  # CONNACK
                    body = pkt["body"]
                    rc = body[1] if len(body) >= 2 else 1
                    if rc != 0:
                        raise ConnectionError(f"Cloud MQTT connection rejected rc={rc}")
                    self.connected = True
                    LOGGER.info("Local MQTT proxy connected to cloud broker (gateway %s)",
                                self.session.gateway_id)
                    manager = self.session.manager
                    manager.record_message(
                        "direction.local_to_cloud",
                        localize(manager.hass, "direction.cloud_broker"),
                        localize(
                            manager.hass,
                            "system.cloud_connected",
                            gateway_id=self.session.gateway_id,
                        ),
                    )
                    await self._resubscribe()
                elif ptype == 3:  # command from cloud
                    await self._handle_cloud_publish(pkt)
                elif ptype == 12:
                    await self._send_raw(b"\xd0\x00")
                elif ptype in (4, 9, 11, 13):
                    pass
            now = time.monotonic()
            if now - last_ping >= 50:
                await self._send_raw(b"\xc0\x00")
                last_ping = now

    async def _resubscribe(self):
        for raw in list(self.session.subscribe_raws.values()):
            try:
                await self._send_raw(raw)
            except Exception as err:
                LOGGER.debug("Failed to replay cloud subscriptions: %s", err)
                break

    async def _handle_cloud_publish(self, pkt: dict):
        topic = pkt.get("topic")
        payload = pkt.get("payload", b"")
        qos = pkt.get("qos", 0)
        pid = pkt.get("pid")
        if qos == 1 and pid is not None:
            try:
                await self._send_raw(_build_puback(pid))
            except Exception:
                pass
        if not topic:
            return
        LOGGER.debug("Cloud MQTT command topic=%s payload=%s",
                     topic, payload.decode("utf-8", "replace")[:500])
        manager = self.session.manager
        manager.cloud_command_count += 1
        manager.record_message("direction.cloud_to_gateway", topic, payload)
        # Deliver cloud commands at QoS0; the gateway echoes an update.
        await self.session.publish_to_gateway(topic, payload, qos=0)


class _GatewaySession:
    """MQTT connection session for a single gateway."""

    def __init__(self, manager: "LocalProxyManager", reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, peer):
        self.manager = manager
        self.reader = reader
        self.writer = writer
        self.peer = peer
        self.task: asyncio.Task | None = None
        self.connected = True
        self._cleaned = False
        self._write_lock = asyncio.Lock()
        self._pid = 0

        self.gateway_id: int | None = None
        self.product_key: str | None = None
        self.client_id = ""
        self.connect_raw = b""
        self.keepalive = 120
        self.subscribe_raws: dict[int, bytes] = {}
        self.get_topic: str | None = None
        self.update_topic: str | None = None
        self.upstream: _CloudUpstream | None = None

    def _next_pid(self) -> int:
        self._pid = (self._pid % 65535) + 1
        return self._pid

    async def _send_raw(self, data: bytes):
        if self._cleaned:
            raise ConnectionError("Session is closed")
        async with self._write_lock:
            self.writer.write(data)
            await self.writer.drain()

    async def publish_to_gateway(self, topic: str, payload: bytes | str,
                                 qos: int = 0, retain: bool = False) -> bool:
        if not self.connected or self._cleaned:
            return False
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        pid = self._next_pid() if qos > 0 else None
        pkt = _build_publish(topic, payload, qos=qos, pid=pid, retain=retain)
        try:
            await self._send_raw(pkt)
            return True
        except Exception as err:
            LOGGER.warning("Failed to publish MQTT message to gateway: %s", err)
            return False

    async def close(self):
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:
                pass
        self.connected = False

    def _parse_client_id(self, client_id: str):
        match = re.match(r"^([^.]+)\.(\d+)\|", client_id)
        if match:
            self.product_key = match.group(1)
            try:
                self.gateway_id = int(match.group(2))
            except ValueError:
                pass

    def _derive_topics(self):
        if not self.product_key or self.gateway_id is None:
            return
        prefix = f"/{self.product_key}/{self.gateway_id}/user"
        if not self.get_topic:
            self.get_topic = f"{prefix}/get"
        if not self.update_topic:
            self.update_topic = f"{prefix}/update"

    def _update_topics_from_filter(self, topic_filter: str):
        if topic_filter.endswith("/user/get"):
            self.get_topic = topic_filter
        elif topic_filter.endswith("/user/update"):
            self.update_topic = topic_filter
        match = re.match(r"^/([^/]+)/(\d+)/user/", topic_filter)
        if match:
            if not self.product_key:
                self.product_key = match.group(1)
            if self.gateway_id is None:
                try:
                    self.gateway_id = int(match.group(2))
                except ValueError:
                    pass
        self._derive_topics()

    async def _bind_if_needed(self):
        if self.gateway_id is None:
            return
        old = self.manager.register_gateway_session(self)
        if old is not None and old is not self:
            await old.close()
        self._ensure_upstream()

    def _ensure_upstream(self):
        if not self.manager.cloud_sync or self.upstream is not None:
            return
        if self.gateway_id is None or not self.connect_raw:
            return
        host, port = self.manager.get_upstream_target(self.gateway_id, self.product_key)
        if not host:
            return
        self.upstream = _CloudUpstream(self, host, port)
        self.upstream.start()

    async def run(self):
        self.task = asyncio.current_task()
        buffer = bytearray()
        try:
            while not self._cleaned:
                data = await self.reader.read(4096)
                if not data:
                    break
                buffer.extend(data)
                while True:
                    pkt = _extract_packet(buffer)
                    if pkt is None:
                        break
                    await self._handle_packet(pkt)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            LOGGER.debug("Gateway MQTT session error (%s): %s", self.peer, err)
        finally:
            await self._cleanup()

    async def _handle_packet(self, pkt: dict):
        ptype = pkt["type"]
        if ptype == 1:  # CONNECT
            self.connect_raw = pkt["raw"]
            self.client_id = pkt.get("client_id", "")
            self.keepalive = pkt.get("keepalive", 120)
            self._parse_client_id(self.client_id)
            self._derive_topics()
            await self._send_raw(b"\x20\x02\x00\x00")  # CONNACK rc=0
            LOGGER.info("Gateway connected to local MQTT (clientid=%s, gateway_id=%s)",
                        self.client_id, self.gateway_id)
            self.manager.record_gateway_connect(self)
            self.manager.record_message("direction.gateway_to_local", "CONNECT", self.client_id)
            await self._bind_if_needed()
        elif ptype == 8:  # SUBSCRIBE
            pid = pkt["pid"]
            filters = pkt.get("filters", [])
            for topic_filter, _qos in filters:
                self._update_topics_from_filter(topic_filter)
            self.subscribe_raws[pid] = pkt["raw"]
            await self._bind_if_needed()
            if self.upstream is not None and self.upstream.connected:
                await self.upstream.forward_raw(pkt["raw"])
            codes = []
            for topic_filter, _qos in filters:
                if (topic_filter.endswith("/user/get")
                        or topic_filter.endswith("/user/userInfo/get")
                        or topic_filter.endswith("/user/version/get")
                        or topic_filter.endswith("/user/common/get")):
                    codes.append(1)
                else:
                    # Match cloud behavior: reject log/update, update and update/error
                    codes.append(0x80)
            await self._send_raw(_build_suback(pid, codes))
        elif ptype == 3:  # PUBLISH
            qos = pkt.get("qos", 0)
            pid = pkt.get("pid")
            if qos == 1 and pid is not None:
                await self._send_raw(_build_puback(pid))
            elif qos == 2 and pid is not None:
                await self._send_raw(b"\x50\x02" + pid.to_bytes(2, "big"))
            topic = pkt.get("topic", "")
            payload = pkt.get("payload", b"")
            if self.upstream is not None and self.upstream.connected:
                await self.upstream.forward_raw(pkt["raw"])
            self.manager.handle_gateway_publish(self, topic, payload)
        elif ptype == 10:  # UNSUBSCRIBE
            pid = pkt["pid"]
            if self.upstream is not None and self.upstream.connected:
                await self.upstream.forward_raw(pkt["raw"])
            await self._send_raw(b"\xb0\x02" + pid.to_bytes(2, "big"))
        elif ptype == 12:  # PINGREQ
            await self._send_raw(b"\xd0\x00")
        elif ptype == 14:  # DISCONNECT
            await self.close()
        elif ptype in (4, 6, 7):
            pass
        else:
            LOGGER.debug("Ignoring MQTT packet type %s", ptype)

    async def _cleanup(self):
        if self._cleaned:
            return
        self._cleaned = True
        self.connected = False
        upstream = self.upstream
        self.upstream = None
        if upstream is not None:
            try:
                await upstream.stop()
            except Exception:
                pass
        if self.writer is not None:
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except Exception:
                pass
        self.manager.unregister_session(self)


# ---------------------------------------------------------------------------
# Local proxy manager
# ---------------------------------------------------------------------------


class LocalProxyManager:
    """Manage local MQTT/HTTP services, state merge and coordinator callbacks."""

    def __init__(self, hass: HomeAssistant, entry_id: str, options: dict,
                 cache: dict | None, store=None):
        self.hass = hass
        self.entry_id = entry_id
        self.options = dict(options or {})
        self.store = store
        self.cache: dict = cache if isinstance(cache, dict) else {}

        self.mode = resolve_local_mode(self.options)
        self.local_enabled = self.mode != MODE_CLOUD_ONLY
        self.http_port = int(self.options.get(CONF_LOCAL_HTTP_PORT, DEFAULT_LOCAL_HTTP_PORT))
        self.mqtt_port = int(self.options.get(CONF_LOCAL_MQTT_PORT, DEFAULT_LOCAL_MQTT_PORT))
        self.offline_mode = self.mode == MODE_LOCAL_ONLY
        self.cloud_sync = self.mode == MODE_LOCAL_FIRST
        self.configured_host = str(self.options.get(CONF_LOCAL_HOST, "") or "").strip()
        self.product_key_fallback = str(self.options.get(CONF_LOCAL_PRODUCT_KEY, "") or "").strip()

        self.sessions: set[_GatewaySession] = set()
        self.gateway_sessions: dict[int, _GatewaySession] = {}
        self.gateway_states: dict[int, dict] = {}
        self.gateway_updated_at: dict[int, float] = {}
        self.gateway_updated_wall: dict[int, float] = {}
        self.gateway_connect_counts: dict[int, int] = {}
        self.gateway_disconnect_counts: dict[int, int] = {}
        self.cloud_items: dict[int, dict] = {}
        self.known_gateway_ids: set[int] = set()

        self.messages: deque[dict] = deque(maxlen=120)
        self.gateway_update_count = 0
        self.cloud_command_count = 0
        self.local_command_count = 0
        self.started_wall = time.time()

        self.on_local_update: Callable[[], None] | None = None
        self.on_gateway_disconnect: Callable[[int], None] | None = None

        self._mqtt_server: asyncio.AbstractServer | None = None
        self._http_runner: web.AppRunner | None = None
        self._http_site: web.TCPSite | None = None
        self._local_ip: str | None = None
        self._stopping = False

        gateway_map = self.cache.get("gateway_map")
        self.cache["gateway_map"] = gateway_map if isinstance(gateway_map, dict) else {}
        device_secrets = self.cache.get("device_secrets")
        self.cache["device_secrets"] = device_secrets if isinstance(device_secrets, dict) else {}
        mqtt_info = self.cache.get("mqtt_info")
        self.cache["mqtt_info"] = mqtt_info if isinstance(mqtt_info, dict) else {}

    # ----- Lifecycle ----------------------------------------------------

    async def async_start(self):
        if not self.local_enabled:
            LOGGER.info("Local proxy is disabled by the selected mode")
            return
        if not self.configured_host and not self._local_ip:
            try:
                detected_host = await self.hass.async_add_executor_job(
                    self._resolve_local_host
                )
                if detected_host:
                    self._local_ip = detected_host
            except Exception:
                LOGGER.debug("Failed to auto-detect local host address", exc_info=True)
        try:
            self._mqtt_server = await asyncio.start_server(
                self._handle_client, "0.0.0.0", self.mqtt_port)
            LOGGER.info("Local MQTT proxy started on 0.0.0.0:%s", self.mqtt_port)
        except OSError as err:
            LOGGER.error("Failed to start local MQTT proxy on port %s: %s", self.mqtt_port, err)

        if self.http_port:
            try:
                app = web.Application()
                app.router.add_route("*", "/{tail:.*}", self._handle_http)
                self._http_runner = web.AppRunner(
                    app, access_log=None, shutdown_timeout=2.0)
                await self._http_runner.setup()
                self._http_site = web.TCPSite(self._http_runner, "0.0.0.0", self.http_port)
                await self._http_site.start()
                LOGGER.info("Local HTTP bootstrap service started on 0.0.0.0:%s", self.http_port)
            except OSError as err:
                LOGGER.error("Failed to start local HTTP bootstrap service on port %s: %s", self.http_port, err)
                if self._http_runner is not None:
                    try:
                        await self._http_runner.cleanup()
                    except Exception:
                        pass
                    self._http_runner = None
                    self._http_site = None

    async def async_stop(self):
        self._stopping = True
        server = self._mqtt_server
        self._mqtt_server = None
        if server is not None:
            server.close()
        tasks = []
        for session in list(self.sessions):
            task = session.task
            if task is not None and not task.done():
                tasks.append(task)
                task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=3)
            except asyncio.TimeoutError:
                LOGGER.warning("Timed out waiting for gateway sessions to close")
        if server is not None:
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=2)
            except asyncio.TimeoutError:
                pass
        if self._http_runner is not None:
            try:
                await self._http_runner.cleanup()
            except Exception:
                pass
            self._http_runner = None
            self._http_site = None
        self._stopping = False

    async def async_save_cache(self):
        if self.store is None:
            return
        try:
            await self.store.async_save(self.cache)
        except Exception as err:
            LOGGER.debug("Failed to save local cache: %s", err)

    def _save_cache_delayed(self):
        if self.store is None:
            return
        try:
            self.store.async_delay_save(lambda: self.cache, 60)
        except Exception:
            pass

    # ----- State and gateway management ---------------------------------

    def set_known_gateway_ids(self, gateway_ids):
        for gateway_id in gateway_ids or []:
            try:
                self.known_gateway_ids.add(int(gateway_id))
            except (TypeError, ValueError):
                continue

    def set_cloud_device_info(self, message_info):
        if not isinstance(message_info, list):
            return
        for item in message_info:
            if not isinstance(item, dict) or item.get("gateway_id") is None:
                continue
            try:
                gateway_id = int(item["gateway_id"])
            except (TypeError, ValueError):
                continue
            self.cloud_items[gateway_id] = copy.deepcopy(item)
            self.known_gateway_ids.add(gateway_id)

    def get_upstream_target(self, gateway_id: int, product_key: str | None):
        info = self.cache["mqtt_info"].get(str(gateway_id))
        if isinstance(info, dict):
            host = info.get("host") or info.get("ip")
            port = info.get("port") or 1883
            local_ip = self._local_ip or self.configured_host
            if host and host != local_ip:
                try:
                    return str(host), int(port)
                except (TypeError, ValueError):
                    pass
        if product_key:
            return f"{product_key}.iot-as-mqtt.cn-shanghai.aliyuncs.com", 1883
        return None, None

    def register_gateway_session(self, session: _GatewaySession):
        if session.gateway_id is None:
            return None
        self.known_gateway_ids.add(session.gateway_id)
        old = self.gateway_sessions.get(session.gateway_id)
        self.gateway_sessions[session.gateway_id] = session
        return old

    def unregister_session(self, session: _GatewaySession):
        self.sessions.discard(session)
        gateway_id = session.gateway_id
        if gateway_id is None:
            return
        if self.gateway_sessions.get(gateway_id) is session:
            self.gateway_sessions.pop(gateway_id, None)
            if not self._stopping:
                self.gateway_disconnect_counts[gateway_id] = (
                    self.gateway_disconnect_counts.get(gateway_id, 0) + 1)
                self.record_message(
                    "direction.local_to_cloud", "DISCONNECT", f"gateway_id={gateway_id}")
            if not self._stopping and self.on_gateway_disconnect is not None:
                try:
                    self.on_gateway_disconnect(gateway_id)
                except Exception:
                    LOGGER.exception("Gateway disconnect callback failed")

    def record_gateway_connect(self, session: _GatewaySession):
        """Record local MQTT connect count for diagnostics and the status page."""
        gateway_id = session.gateway_id
        if gateway_id is None:
            return
        self.gateway_connect_counts[gateway_id] = (
            self.gateway_connect_counts.get(gateway_id, 0) + 1)

    def record_message(self, direction: str, topic: str, payload: Any = "") -> None:
        """Append a message to the ring buffer for the status page and debugging."""
        if isinstance(direction, str) and direction.startswith("direction."):
            direction = localize(self.hass, direction)
        if isinstance(payload, bytes):
            text = payload.decode("utf-8", "replace")
        elif isinstance(payload, str):
            text = payload
        else:
            try:
                text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError):
                text = str(payload)
        self.messages.append({
            "ts": time.time(),
            "direction": direction,
            "topic": topic,
            "payload": text[:2000],
        })

    @property
    def local_broker_running(self) -> bool:
        """Return whether the local MQTT listener is currently running."""
        return self._mqtt_server is not None

    def get_wifi_signal(self, gateway_id):
        """Return the raw WiFi signal strength reported by the gateway."""
        try:
            gid = int(gateway_id)
        except (TypeError, ValueError):
            return None
        state = self.gateway_states.get(gid) or {}
        return state.get("wifiSignalStrength")

    def get_last_update_wall(self, gateway_id):
        """Return the wall-clock timestamp of the last gateway report."""
        try:
            return self.gateway_updated_wall.get(int(gateway_id))
        except (TypeError, ValueError):
            return None

    def is_cloud_connected(self, gateway_id) -> bool:
        """Return whether the cloud sync connection for a gateway is online."""
        if not self.cloud_sync:
            return False
        try:
            gid = int(gateway_id)
        except (TypeError, ValueError):
            return False
        session = self.gateway_sessions.get(gid)
        upstream = getattr(session, "upstream", None) if session is not None else None
        return bool(upstream is not None and upstream.connected)

    def get_status(self) -> dict:
        """Build the local proxy status payload for the web page and debug API."""
        now = time.time()
        gateway_ids = sorted(
            set(self.known_gateway_ids)
            | set(self.gateway_sessions)
            | set(self.gateway_states)
        )
        gateways = {}
        for gid in gateway_ids:
            last_update = self.gateway_updated_wall.get(gid)
            gateways[str(gid)] = {
                "connected": self.is_gateway_connected(gid),
                "cloud_connected": self.is_cloud_connected(gid),
                "last_update": last_update,
                "last_update_ago": round(now - last_update, 1) if last_update else None,
                "wifi_signal": self.get_wifi_signal(gid),
                "connect_count": self.gateway_connect_counts.get(gid, 0),
                "disconnect_count": self.gateway_disconnect_counts.get(gid, 0),
                "state": self.gateway_states.get(gid, {}),
            }
        return {
            "now": now,
            "started_wall": self.started_wall,
            "uptime": round(now - self.started_wall, 1),
            "local_enabled": self.local_enabled,
            "local_host": self._resolve_local_host() if self.configured_host or self._local_ip else None,
            "configured_host": self.configured_host,
            "http_port": self.http_port,
            "mqtt_port": self.mqtt_port,
            "mode": self.mode,
            "cloud_sync": self.cloud_sync,
            "offline_mode": self.offline_mode,
            "counters": {
                "gateway_update": self.gateway_update_count,
                "cloud_command": self.cloud_command_count,
                "local_command": self.local_command_count,
            },
            "gateways": gateways,
        }

    def has_active_gateway(self) -> bool:
        return any(session.connected and session.gateway_id is not None
                   for session in self.gateway_sessions.values())

    def is_gateway_connected(self, gateway_id) -> bool:
        try:
            gid = int(gateway_id)
        except (TypeError, ValueError):
            return False
        session = self.gateway_sessions.get(gid)
        return bool(session and session.connected)

    def handle_gateway_publish(self, session: _GatewaySession, topic: str, payload: bytes):
        if not topic:
            return
        if not topic.endswith("/user/update"):
            return
        try:
            obj = json.loads(payload.decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError) as err:
            LOGGER.debug("Failed to parse gateway report JSON: %s", err)
            return
        if not isinstance(obj, dict):
            return
        method = obj.get("method")
        data = obj.get("data")
        if method not in ("update", "allData") or not isinstance(data, dict):
            return
        gateway_id = data.get("gateway_id", session.gateway_id)
        try:
            gateway_id = int(gateway_id)
        except (TypeError, ValueError):
            return
        merged = merge_local_snapshot(self.gateway_states.get(gateway_id), data)
        merged["gateway_id"] = gateway_id
        self.gateway_states[gateway_id] = merged
        self.gateway_updated_at[gateway_id] = time.monotonic()
        self.gateway_updated_wall[gateway_id] = time.time()
        self.gateway_update_count += 1
        self.record_message("direction.gateway_to_local", topic, payload)
        self.known_gateway_ids.add(gateway_id)
        if session.gateway_id is None:
            session.gateway_id = gateway_id
            session._derive_topics()
        if self.on_local_update is not None:
            try:
                self.on_local_update()
            except Exception:
                LOGGER.exception("Local state callback failed")

    def build_message_info(self) -> list[dict]:
        items: list[dict] = []
        for gateway_id, data in self.gateway_states.items():
            session = self.gateway_sessions.get(gateway_id)
            if session is None or not session.connected:
                continue
            base_item = self.cloud_items.get(gateway_id)
            items.append(translate_local_to_cloud_item(gateway_id, data, base_item))
        return items

    async def async_send_command(self, device: XiaowoDevice, option_key: int,
                                 option_value: Any) -> bool:
        if not self.is_gateway_connected(device.gateway_id):
            return False
        payload_obj = build_control_payload(device, option_key, option_value)
        if payload_obj is None:
            return False
        try:
            gid = int(device.gateway_id)
        except (TypeError, ValueError):
            return False
        session = self.gateway_sessions.get(gid)
        if session is None or not session.connected:
            return False
        session._derive_topics()
        topic = session.get_topic or f"/{session.product_key}/{gid}/user/get"
        message = {"method": "update", "data": payload_obj}
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        LOGGER.debug("Local downlink command topic=%s payload=%s", topic, payload)
        ok = await session.publish_to_gateway(topic, payload, qos=1)
        if ok:
            self.local_command_count += 1
            self.record_message("direction.ha_to_gateway", topic, payload)
        return ok

    # ----- Gateway session handling -------------------------------------

    async def _handle_client(self, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter):
        peer = writer.get_extra_info("peername")
        session = _GatewaySession(self, reader, writer, peer)
        session.task = asyncio.current_task()
        self.sessions.add(session)
        try:
            await session.run()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Failed to handle gateway MQTT connection")

    # ----- HTTP bootstrap -----------------------------------------------

    def _resolve_local_host(self) -> str:
        if self.configured_host:
            return self.configured_host
        if self._local_ip:
            return self._local_ip
        for target in (("192.168.1.1", 80), ("223.5.5.5", 53), ("8.8.8.8", 80)):
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(1)
                sock.connect(target)
                ip = sock.getsockname()[0]
                if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                    self._local_ip = ip
                    return ip
            except OSError:
                continue
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
        try:
            ip = socket.gethostbyname(socket.gethostname())
            if ip and not ip.startswith("127."):
                self._local_ip = ip
                return ip
        except OSError:
            pass
        return ""

    def _rewrite_mqtt_info(self, info: dict) -> dict:
        rewritten = copy.deepcopy(info)
        host = self._resolve_local_host()
        if not host:
            LOGGER.warning("Unable to determine HA LAN address; mqttInfo keeps cloud address")
            return rewritten
        rewritten["ip"] = host
        rewritten["host"] = host
        rewritten["port"] = self.mqtt_port
        return rewritten

    def _pick_gateway_id(self):
        if len(self.known_gateway_ids) > 0:
            return sorted(self.known_gateway_ids)[0]
        mqtt_infos = self.cache["mqtt_info"]
        if mqtt_infos:
            try:
                return int(next(iter(mqtt_infos)))
            except (TypeError, ValueError):
                pass
        return None

    def _remember_request_meta(self, query: str):
        params = parse_qs(query)
        if params.get("product_key"):
            product_key = params["product_key"][0]
            if product_key:
                self.cache["product_key"] = product_key
        if params.get("device_id") and params.get("product_key"):
            # Record device_id to gateway ID mapping after the response returns
            pass

    async def _remember_bootstrap(self, path: str, query: str, info: dict):
        params = parse_qs(query)
        if "no/screen/id" in path:
            gateway_id = info.get("gateway_id")
            device_secret = info.get("device_secret")
            if gateway_id is not None:
                try:
                    gid = int(gateway_id)
                except (TypeError, ValueError):
                    gid = gateway_id
                if device_secret:
                    self.cache["device_secrets"][str(gid)] = device_secret
                if params.get("device_id"):
                    self.cache["gateway_map"][params["device_id"][0]] = gid
                try:
                    self.known_gateway_ids.add(int(gid))
                except (TypeError, ValueError):
                    pass
                if params.get("product_key"):
                    self.cache["product_key"] = params["product_key"][0]
        elif "mqttInfo" in path:
            gid = None
            if params.get("gateway_id"):
                gid = params["gateway_id"][0]
            if gid is not None:
                self.cache["mqtt_info"][str(gid)] = copy.deepcopy(info)
                product_key = info.get("product_key") or self.cache.get("product_key")
                if product_key:
                    self.cache["product_key"] = product_key
            # mqttInfo contains topic prefixes and can also discover gateway IDs
            topics = info.get("topic")
            if isinstance(topics, dict):
                for value in topics.values():
                    match = re.match(r"^/([^/]+)/(\d+)/user/", str(value))
                    if match:
                        try:
                            self.known_gateway_ids.add(int(match.group(2)))
                        except ValueError:
                            pass
                        break
        self._save_cache_delayed()

    def _synthesize_bootstrap(self, path: str, query: str) -> dict:
        params = parse_qs(query)
        if "no/screen/id" in path:
            device_id = params.get("device_id", [""])[0]
            if params.get("product_key"):
                product_key = params["product_key"][0]
                if product_key:
                    self.cache["product_key"] = product_key
            gateway_id = self.cache["gateway_map"].get(device_id)
            if gateway_id is None:
                gateway_id = self._pick_gateway_id()
            if gateway_id is None:
                LOGGER.error("Local bootstrap failed: no cached gateway ID")
                return {"message_code": 1, "message_info": "No cached gateway information"}
            try:
                gateway_id = int(gateway_id)
            except (TypeError, ValueError):
                return {"message_code": 1, "message_info": "Invalid gateway ID"}
            secret = self.cache["device_secrets"].get(str(gateway_id))
            if not secret:
                secret = hashlib.md5(f"{device_id}:{gateway_id}".encode()).hexdigest()
            self.cache["device_secrets"][str(gateway_id)] = secret
            if device_id:
                self.cache["gateway_map"][device_id] = gateway_id
            self.known_gateway_ids.add(gateway_id)
            self._save_cache_delayed()
            return {
                "message_code": 0,
                "message_info": {
                    "gateway_id": gateway_id,
                    "device_secret": secret,
                    "status": 1,
                },
            }

        if "mqttInfo" in path:
            gid_param = params.get("gateway_id", [None])[0]
            gateway_id = gid_param
            if gateway_id is None:
                gateway_id = self._pick_gateway_id()
            if gateway_id is None:
                LOGGER.error("Local mqttInfo failed: no cached gateway ID")
                return {"message_code": 1, "message_info": "No cached gateway information"}
            try:
                gateway_id = int(gateway_id)
            except (TypeError, ValueError):
                return {"message_code": 1, "message_info": "Invalid gateway ID"}
            template = self.cache["mqtt_info"].get(str(gateway_id))
            info = copy.deepcopy(template) if isinstance(template, dict) else {}
            product_key = (self.cache.get("product_key") or info.get("product_key")
                           or self.product_key_fallback)
            if not product_key:
                LOGGER.error("Local mqttInfo failed: no cached product_key")
                return {"message_code": 1, "message_info": "No cached product_key"}
            info["product_key"] = product_key
            info["port"] = int(info.get("port") or 1883)
            info["ssl_port"] = int(info.get("ssl_port") or 8883)
            prefix = f"/{product_key}/{gateway_id}/user"
            info["topic"] = {
                "USERINFO": f"{prefix}/userInfo/get",
                "LOG": f"{prefix}/log/update",
                "GET": f"{prefix}/get",
                "VERSION": f"{prefix}/version/get",
                "COMMON": f"{prefix}/common/get",
                "UPDATE": f"{prefix}/update",
                "ERROR": f"{prefix}/update/error",
            }
            info = self._rewrite_mqtt_info(info)
            return {"message_code": 0, "message_info": info}
        return {"message_code": 1, "message_info": "Unknown endpoint"}

    async def _forward_http(self, method: str, path: str, query: str,
                            token: str | None, user_agent: str | None,
                            body: bytes | None = None):
        path_qs = path + (f"?{query}" if query else "")
        base_headers = {}
        if token:
            base_headers["token"] = token
        if user_agent:
            base_headers["User-Agent"] = user_agent
        session = async_get_clientsession(self.hass)
        timeout = aiohttp.ClientTimeout(total=5)
        last_err: Exception | None = None
        for host, is_fallback in ((CLOUD_API_HOST, False), (CLOUD_API_FALLBACK_IP, True)):
            headers = dict(base_headers)
            if is_fallback:
                headers["Host"] = CLOUD_API_HOST
            url = f"http://{host}{path_qs}"
            try:
                async with session.request(
                        method, url, headers=headers,
                        data=body if method not in ("GET", "HEAD") else None,
                        timeout=timeout) as response:
                    text = await response.text()
                    return response.status, text, response.headers.get("Content-Type")
            except (asyncio.TimeoutError, aiohttp.ClientError) as err:
                last_err = err
                continue
        if last_err is not None:
            raise last_err
        raise ConnectionError("Cloud HTTP API is unreachable")

    def _dashboard_html(self) -> str:
        """Render the local status page with translated labels."""
        messages = {
            key: localize(self.hass, key) for key in DASHBOARD_TRANSLATION_KEYS
        }
        return _DASHBOARD_HTML.replace(
            "__I18N_JSON__", json.dumps(messages, ensure_ascii=False)
        )

    @staticmethod
    def _json_response(payload: dict, status: int = 200) -> web.Response:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return web.Response(status=status, body=body,
                            headers={"Content-Type": "application/json"})

    async def _handle_bootstrap(self, request: web.Request) -> web.StreamResponse:
        path = request.path
        query = request.query_string
        self._remember_request_meta(query)
        token = request.headers.get("token")
        user_agent = request.headers.get("User-Agent")
        try:
            status, text, content_type = await self._forward_http(
                "GET", path, query, token, user_agent)
            if status == 200:
                try:
                    payload = json.loads(text)
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and payload.get("message_code") == 0:
                    info = payload.get("message_info")
                    if isinstance(info, dict):
                        await self._remember_bootstrap(path, query, info)
                        if "mqttInfo" in path:
                            payload = dict(payload)
                            payload["message_info"] = self._rewrite_mqtt_info(info)
                        return self._json_response(payload)
            if content_type:
                return web.Response(status=status, text=text,
                                    headers={"Content-Type": content_type})
            return web.Response(status=status, text=text)
        except (asyncio.TimeoutError, aiohttp.ClientError, ConnectionError) as err:
            LOGGER.debug("Cloud bootstrap forwarding failed, synthesizing locally: %s", err)
            payload = self._synthesize_bootstrap(path, query)
            status = 200 if payload.get("message_code") == 0 else 503
            return self._json_response(payload, status=status)
        except Exception as err:
            LOGGER.exception("Bootstrap endpoint error: %s", err)
            return self._json_response({"message_code": 1, "message_info": str(err)}, status=500)

    async def _handle_http(self, request: web.Request) -> web.StreamResponse:
        path = request.path
        if request.method == "GET" and path in ("/", "/local"):
            return web.Response(text=self._dashboard_html(), content_type="text/html", charset="utf-8")
        if request.method == "GET" and path == "/api/status":
            return self._json_response(self.get_status())
        if request.method == "GET" and path == "/api/messages":
            try:
                limit = int(request.query.get("limit", "80"))
            except (TypeError, ValueError):
                limit = 80
            limit = max(1, min(limit, 120))
            return self._json_response({"messages": list(self.messages)[-limit:]})
        if request.method == "GET" and path.startswith("/ciaowarm/device/v1/gateway/"):
            return await self._handle_bootstrap(request)
        # Forward all other requests to the cloud unchanged.
        try:
            body = await request.read() if request.method not in ("GET", "HEAD") else None
            status, text, content_type = await self._forward_http(
                request.method, path, request.query_string,
                request.headers.get("token"), request.headers.get("User-Agent"), body)
            headers = {"Content-Type": content_type} if content_type else {}
            return web.Response(status=status, text=text, headers=headers)
        except Exception as err:
            LOGGER.debug("HTTP forwarding failed: %s", err)
            return web.Response(status=502, text="upstream unavailable")
