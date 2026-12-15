#!/usr/bin/env python3
"""
D-Bus Grid Sensor Service for Victron Venus OS

Subscribes to MQTT topics from ESPHome CT grid sensor and registers
as com.victronenergy.grid on D-Bus, exposing grid metrics.

D-Bus Paths (com.victronenergy.grid):
- /Ac/Power                - Total AC power (W, positive = import, negative = export)
- /Ac/L1/Power             - L1 AC power (W)
- /Ac/L1/Voltage           - L1 voltage (V)
- /Ac/L1/Current           - L1 current (A)
- /Ac/Energy/Forward       - Total energy imported (kWh)
- /Ac/Energy/Reverse       - Total energy exported (kWh)
- /Ac/Frequency            - Grid frequency (Hz)
- /Status                  - 0=OK, 1=Warning, 2=Error
- /CustomName              - User-defined name
- /DeviceInstance          - Device instance number
- /Connected               - 1=connected, 0=disconnected
- /ErrorCode               - Error code (0=none)
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import paho.mqtt.client as mqtt
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
from paho.mqtt.client import ConnectFlags, DisconnectFlags
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode

# Victron ships vedbus with Venus OS; it is not a PyPI package.
sys.path.insert(0, "/opt/victronenergy/dbus-systemcalc-py/ext/velib_python")
try:
    from vedbus import VeDbusService
except ImportError:
    sys.stderr.write("Error: Venus OS velib_python/vedbus is unavailable\n")
    sys.exit(1)


VERSION = "0.0.0+state"

# Configuration from environment
MQTT_BROKER = os.getenv("MQTT_BROKER", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USERNAME = os.getenv("MQTT_USERNAME", "")
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "")
MQTT_TOPIC_PREFIX = os.getenv("MQTT_TOPIC_PREFIX", "grid-sensor")

# D-Bus well-known name elements may not start with a digit.
DBUS_SUFFIX = os.getenv("DBUS_INSTANCE", "42")
if not re.fullmatch(r"\w+", DBUS_SUFFIX, flags=re.ASCII):
    raise ValueError("DBUS_INSTANCE must contain only letters, digits, or underscores")
DBUS_SERVICE_NAME = f"com.victronenergy.grid.esphome_{DBUS_SUFFIX}"
DEVICE_INSTANCE = int(os.getenv("DEVICE_INSTANCE", "42"))
CUSTOM_NAME = os.getenv("CUSTOM_NAME", "ESPHome CT Grid Sensor")
RECONNECT_DELAY = int(os.getenv("RECONNECT_DELAY", "5"))
MQTT_KEEPALIVE = int(os.getenv("MQTT_KEEPALIVE", "60"))
POWER_STALE_TIMEOUT = 30

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("dbus-grid-service")


@dataclass
class GridData:
    """Container for grid sensor data"""

    power: float = 0.0  # W
    # Instantaneous AC readings stay unset until a validated sample arrives.
    voltage: float | None = None  # V
    current: float | None = None  # A
    energy_forward: float = 0.0  # kWh
    energy_reverse: float = 0.0  # kWh
    frequency: float | None = None  # Hz
    status: int = 0  # Zero means OK; one means warning; two means error.
    last_update: float = field(default_factory=time.monotonic)
    connected: bool = False


def normalize_payload(topic: str, payload: object) -> dict[str, Any]:
    """Normalize and validate a complete MQTT sample before updating retained state."""
    prefix = MQTT_TOPIC_PREFIX.rstrip("/") + "/"
    if not topic.startswith(prefix):
        return {}
    suffix = topic[len(prefix) :]
    metrics = ("power", "voltage", "current", "energy_forward", "energy_reverse", "frequency")
    metric = next((name for name in metrics if suffix in (name, f"sensor/grid_{name}/state")), None)
    if metric is not None and not isinstance(payload, dict):
        payload = {metric: payload}
    elif metric is not None and isinstance(payload, dict) and "value" in payload:
        payload = {metric: payload["value"]}
    elif suffix == "status" and isinstance(payload, str):
        payload = {"status": payload}
    if not isinstance(payload, dict):
        return {}
    return validate_sample(payload, metrics)


def validate_sample(payload: dict[str, Any], metrics: tuple[str, ...]) -> dict[str, Any]:
    """Validate every value before exposing the sample to retained state."""
    # Validate the whole sample before modifying any retained readings.
    values: dict[str, Any] = {}
    for name in metrics:
        if name in payload:
            if isinstance(payload[name], bool):
                raise ValueError("Boolean sensor value")
            value = float(payload[name])
            if not math.isfinite(value):
                raise ValueError("Non-finite sensor value")
            values[name] = value
    if "status" in payload:
        if payload["status"] not in ("online", "offline"):
            raise ValueError("Unknown sensor availability")
        values["status"] = payload["status"]
    return values


class DBusGridService:
    """D-Bus service registrating as Victron grid meter"""

    def __init__(self, service_name: str, device_instance: int, custom_name: str):
        self.service_name = service_name
        self.device_instance = device_instance
        self.custom_name = custom_name
        self.data = GridData()
        self.dbus_service: VeDbusService | None = None
        self.running = False
        self._lock = threading.Lock()

    def setup_dbus(self) -> None:
        """Initialize D-Bus service with all required paths"""
        DBusGMainLoop(set_as_default=True)

        self.dbus_service = VeDbusService(self.service_name, register=False)

        # Management paths
        self.dbus_service.add_path("/Mgmt/ProcessName", "dbus-grid-service")
        self.dbus_service.add_path("/Mgmt/ProcessVersion", VERSION)
        self.dbus_service.add_path("/Mgmt/Connection", "MQTT")

        # Device info
        self.dbus_service.add_path("/DeviceInstance", self.device_instance)
        self.dbus_service.add_path("/ProductId", 0xFFFF)
        self.dbus_service.add_path("/ProductName", self.custom_name)
        self.dbus_service.add_path("/CustomName", self.custom_name)
        self.dbus_service.add_path("/FirmwareVersion", VERSION)
        self.dbus_service.add_path("/HardwareVersion", "ESP32-SCT013")
        self.dbus_service.add_path("/Connected", 0)

        # Grid AC paths (com.victronenergy.grid standard)
        self.dbus_service.add_path("/Ac/Power", None, writeable=True)
        self.dbus_service.add_path("/Ac/L1/Power", None, writeable=True)
        self.dbus_service.add_path("/Ac/L1/Voltage", None, writeable=True)
        self.dbus_service.add_path("/Ac/L1/Current", None, writeable=True)
        self.dbus_service.add_path("/Ac/Energy/Forward", None, writeable=True)
        self.dbus_service.add_path("/Ac/Energy/Reverse", None, writeable=True)
        self.dbus_service.add_path("/Ac/Frequency", None, writeable=True)

        # Status paths
        self.dbus_service.add_path("/Status", 0, writeable=True)
        self.dbus_service.add_path("/ErrorCode", 0, writeable=True)

        self.dbus_service.register()
        logger.info(f"D-Bus service registered: {self.service_name}")

    def update_from_mqtt(
        self, topic: str, payload: Any, *, received_at: float | None = None, retained: bool = False
    ) -> None:
        """Accept flat JSON objects, per-topic numbers, and ESPHome state topics.

        This runs on the GLib thread. Only a valid power sample refreshes the
        meter's freshness; availability, energy counters and broker-retained
        instantaneous readings cannot establish a new measurement.
        """
        payload = normalize_payload(topic, payload)
        if retained:
            # Broker replay has no trustworthy measurement time. Keep cumulative
            # counters and availability, but never replay instantaneous readings.
            payload = {
                key: value
                for key, value in payload.items()
                if key in ("energy_forward", "energy_reverse", "status")
            }
        values = {key: value for key, value in payload.items() if key != "status"}
        with self._lock:
            for name, value in values.items():
                setattr(self.data, name, value)
            if "power" in values:
                self.data.last_update = time.monotonic() if received_at is None else received_at
                self.data.connected = (
                    0 <= time.monotonic() - self.data.last_update <= POWER_STALE_TIMEOUT
                )
                self.data.status = 0 if self.data.connected else 2
            # An online LWT is availability, not a fresh measurement.
            if payload.get("status") == "offline":
                self.data.connected = False
                self.data.status = 2
            if values or "status" in payload:
                self._push_to_dbus()

    def mark_disconnected(self) -> bool:
        """Invalidate the meter after broker or ESP availability loss."""
        with self._lock:
            self.data.connected = False
            self.data.status = 2
            self._push_to_dbus()
        return False

    def _push_to_dbus(self) -> None:
        """Push current data to D-Bus"""
        if not self.dbus_service:
            return

        try:
            # Power values (positive = import, negative = export)
            self.dbus_service["/Ac/Power"] = self.data.power if self.data.connected else None
            self.dbus_service["/Ac/L1/Power"] = self.data.power if self.data.connected else None
            # Instantaneous voltage/current/frequency: only when connected AND measured.
            self.dbus_service["/Ac/L1/Voltage"] = (
                self.data.voltage if self.data.connected and self.data.voltage is not None else None
            )
            self.dbus_service["/Ac/L1/Current"] = (
                self.data.current if self.data.connected and self.data.current is not None else None
            )
            self.dbus_service["/Ac/Energy/Forward"] = self.data.energy_forward
            self.dbus_service["/Ac/Energy/Reverse"] = self.data.energy_reverse
            self.dbus_service["/Ac/Frequency"] = (
                self.data.frequency
                if self.data.connected and self.data.frequency is not None
                else None
            )

            # Connection status: 1 on D-Bus = connected
            self.dbus_service["/Connected"] = 1 if self.data.connected else 0
            self.dbus_service["/Status"] = self.data.status
            self.dbus_service["/ErrorCode"] = 0 if self.data.connected else 1

        except Exception as e:
            logger.exception("Failed to update D-Bus: %s", e)

    def check_connection_timeout(self) -> None:
        """Check if MQTT data is stale and mark disconnected"""
        with self._lock:
            if (
                time.monotonic() - self.data.last_update > POWER_STALE_TIMEOUT
                and self.data.connected
            ):
                logger.warning("MQTT data stale, marking disconnected")
                self.data.connected = False
                self.data.status = 2
                self._push_to_dbus()


class MQTTHandler:
    """MQTT client handler for grid sensor"""

    def __init__(self, dbus_service: DBusGridService):
        self.dbus_service = dbus_service
        self.client = mqtt.Client(
            client_id=f"dbus-grid-service-{DEVICE_INSTANCE}",
            callback_api_version=CallbackAPIVersion.VERSION2,
        )
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.on_subscribe = self._on_subscribe

        if MQTT_USERNAME:
            self.client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: ConnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None,
    ) -> None:
        if reason_code == 0:
            logger.info(f"MQTT connected to {MQTT_BROKER}:{MQTT_PORT}")
            # Subscribe to all grid sensor topics
            topics = [(f"{MQTT_TOPIC_PREFIX}/#", 0)]
            client.subscribe(topics)
        else:
            logger.error(f"MQTT connection failed: {reason_code}")

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        disconnect_flags: DisconnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None,
    ) -> None:
        logger.warning(f"MQTT disconnected: {reason_code}")
        GLib.idle_add(self.dbus_service.mark_disconnected)

    def _on_subscribe(
        self,
        client: mqtt.Client,
        userdata: Any,
        mid: int,
        reason_codes: list[ReasonCode],
        properties: Properties,
    ) -> None:
        logger.debug(f"MQTT subscribed: mid={mid}")

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        received_at = time.monotonic()
        try:
            topic = msg.topic
            raw = msg.payload.decode()
            payload = (
                raw
                if topic == f"{MQTT_TOPIC_PREFIX}/status" and raw in ("online", "offline")
                else json.loads(raw)
            )

            logger.debug(f"MQTT: {topic} = {payload}")
            # Only GLib may access the D-Bus connection.
            GLib.idle_add(self._apply_message, topic, payload, received_at, bool(msg.retain))

        except json.JSONDecodeError:
            logger.warning("Invalid JSON on %s: %r", msg.topic, msg.payload)
        except Exception as e:
            logger.exception("Error processing MQTT message: %s", e)

    def _apply_message(self, topic: str, payload: Any, received_at: float, retained: bool) -> bool:
        try:
            self.dbus_service.update_from_mqtt(
                topic, payload, received_at=received_at, retained=retained
            )
        except (TypeError, ValueError) as exc:
            logger.warning("Invalid grid measurement on %s: %s", topic, exc)
        return False

    def connect(self) -> bool:
        try:
            self.client.connect_async(MQTT_BROKER, MQTT_PORT, MQTT_KEEPALIVE)
            self.client.loop_start()
            return True
        except Exception as e:
            logger.exception("MQTT connect error: %s", e)
            return False

    def disconnect(self) -> None:
        self.client.disconnect()
        self.client.loop_stop()


def create_pid_file(pid_path: str) -> None:
    """Create PID file for daemontools"""
    try:
        with open(pid_path, "w") as f:
            f.write(str(os.getpid()))
    except Exception as e:
        logger.warning(f"Could not write PID file: {e}")


def remove_pid_file(pid_path: str) -> None:
    """Remove PID file on exit"""
    with contextlib.suppress(Exception):
        os.remove(pid_path)


def main() -> int:
    """Main entry point"""
    logger.info("Starting dbus-grid-service")

    # Setup signal handlers
    shutdown = threading.Event()

    def signal_handler(signum: int, frame: object) -> None:
        logger.info(f"Received signal {signum}, shutting down...")
        shutdown.set()

    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Create PID file
    pid_path = "/run/dbus-grid-service.pid"
    create_pid_file(pid_path)

    mqtt_handler = None
    try:
        # Initialize D-Bus service
        dbus_service = DBusGridService(DBUS_SERVICE_NAME, DEVICE_INSTANCE, CUSTOM_NAME)
        dbus_service.setup_dbus()

        # Initialize MQTT handler
        mqtt_handler = MQTTHandler(dbus_service)

        # Connect to MQTT
        if not mqtt_handler.connect():
            logger.error("Failed to connect to MQTT, retrying...")
            time.sleep(RECONNECT_DELAY)
            if not mqtt_handler.connect():
                logger.error("MQTT connection failed permanently")
                return 1

        # Push initial values
        dbus_service._push_to_dbus()

        # Setup periodic connection check
        def periodic_check() -> bool:
            dbus_service.check_connection_timeout()
            return True  # Continue timeout

        GLib.timeout_add_seconds(10, periodic_check)

        logger.info("Service running. Press Ctrl+C to stop.")

        # Run GLib main loop
        loop = GLib.MainLoop()

        def check_shutdown() -> bool:
            if shutdown.is_set():
                loop.quit()
                return False
            return True

        GLib.timeout_add_seconds(1, check_shutdown)
        loop.run()

    except Exception as e:
        logger.exception(f"Fatal error: {e}")
        return 1

    finally:
        logger.info("Shutting down...")
        if mqtt_handler is not None:
            mqtt_handler.disconnect()
        remove_pid_file(pid_path)

    return 0


if __name__ == "__main__":
    sys.exit(main())
