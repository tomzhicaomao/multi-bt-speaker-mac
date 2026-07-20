"""
DeviceConfig — Persistente Per-Device-Einstellungen fuer Multi-BT-Speaker.

Speichert und laedt Einstellungen als JSON in ~/.audiorouter/devices.json.
Jedes Device ist nach UID indexiert.

Felder pro Device:
  - name: Anzeigename
  - delay_ms: Delay-Kompensation in Millisekunden (0-500)
  - volume: Lautstaerke (0.0-1.0)
  - channel_route: stereo|left|right|mono
  - crossover: full|lowpass|highpass
  - crossover_freq_hz: Crossover-Frequenz (20-20000, default 200)
"""

import json
import logging
import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict

logger = logging.getLogger(__name__)

CONFIG_DIR = Path.home() / ".audiorouter"
DEVICES_FILE = CONFIG_DIR / "devices.json"


@dataclass(frozen=True)
class DeviceSettings:
    """Einstellungen fuer ein einzelnes Audio-Device."""
    name: str = ""
    delay_ms: int = 0
    volume: float = 1.0
    channel_route: str = "stereo"
    crossover: str = "full"
    crossover_freq_hz: int = 200

    def with_updates(self, **kwargs) -> "DeviceSettings":
        """Erstellt eine Kopie mit aktualisierten Feldern (immutable update)."""
        d = asdict(self)
        d.update(kwargs)
        return DeviceSettings(**d)


@dataclass
class MultichannelConfig:
    """Konfiguration fuer Multi-Channel-Routing (5.1/7.1)."""
    enabled: bool = False
    layout: str = "5.1"  # "5.1" or "7.1"
    channel_mapping: Dict[int, str] = None  # channel_number -> device_uid

    def __post_init__(self):
        if self.channel_mapping is None:
            self.channel_mapping = {}

    def with_updates(self, **kwargs) -> "MultichannelConfig":
        """Erstellt eine Kopie mit aktualisierten Feldern."""
        d = asdict(self)
        d.update(kwargs)
        return MultichannelConfig(**d)


def load_device_config() -> Dict[str, DeviceSettings]:
    """Laedt die Per-Device-Konfiguration aus devices.json."""
    if not DEVICES_FILE.exists():
        return {}
    try:
        with open(DEVICES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        result: Dict[str, DeviceSettings] = {}
        devices = data.get("devices", {})
        for uid, settings in devices.items():
            result[uid] = DeviceSettings(
                name=settings.get("name", ""),
                delay_ms=int(settings.get("delay_ms", 0)),
                volume=float(settings.get("volume", 1.0)),
                channel_route=settings.get("channel_route", "stereo"),
                crossover=settings.get("crossover", "full"),
                crossover_freq_hz=int(settings.get("crossover_freq_hz", 200)),
            )
        return result
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        logger.warning(f"Device-Konfiguration konnte nicht gelesen werden: {e}")
        return {}


def save_device_config(devices: Dict[str, DeviceSettings]):
    """Speichert die Per-Device-Konfiguration in devices.json."""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "devices": {
                uid: asdict(settings)
                for uid, settings in devices.items()
            }
        }
        tmp_path = DEVICES_FILE.with_suffix(".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(DEVICES_FILE)
        logger.debug(f"Device-Konfiguration gespeichert: {DEVICES_FILE}")
    except OSError as e:
        logger.error(f"Device-Konfiguration konnte nicht gespeichert werden: {e}")


MULTICHANNEL_FILE = CONFIG_DIR / "multichannel.json"


def load_multichannel_config() -> MultichannelConfig:
    """Laedt die Multi-Channel-Konfiguration aus multichannel.json."""
    if not MULTICHANNEL_FILE.exists():
        return MultichannelConfig()
    try:
        with open(MULTICHANNEL_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Convert string keys back to int
        channel_mapping = {}
        for k, v in data.get("channel_mapping", {}).items():
            channel_mapping[int(k)] = v
        return MultichannelConfig(
            enabled=data.get("enabled", False),
            layout=data.get("layout", "5.1"),
            channel_mapping=channel_mapping,
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        logger.warning(f"Multi-Channel-Konfiguration konnte nicht gelesen werden: {e}")
        return MultichannelConfig()


def save_multichannel_config(config: MultichannelConfig):
    """Speichert die Multi-Channel-Konfiguration in multichannel.json."""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = {
            "enabled": config.enabled,
            "layout": config.layout,
            "channel_mapping": {str(k): v for k, v in config.channel_mapping.items()},
        }
        tmp_path = MULTICHANNEL_FILE.with_suffix(".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(MULTICHANNEL_FILE)
        logger.debug(f"Multi-Channel-Konfiguration gespeichert: {MULTICHANNEL_FILE}")
    except OSError as e:
        logger.error(f"Multi-Channel-Konfiguration konnte nicht gespeichert werden: {e}")


class DeviceConfigManager:
    """Verwaltet per-device Einstellungen mit Auto-Persistenz."""

    def __init__(self):
        self._config: Dict[str, DeviceSettings] = load_device_config()
        self._multichannel: MultichannelConfig = load_multichannel_config()

    def get(self, uid: str) -> DeviceSettings:
        """Gibt die Einstellungen fuer ein Device zurueck."""
        return self._config.get(uid, DeviceSettings())

    def update(self, uid: str, **kwargs) -> DeviceSettings:
        """Aktualisiert ein Device und speichert automatisch."""
        current = self._config.get(uid, DeviceSettings())
        updated = current.with_updates(**kwargs)
        self._config[uid] = updated
        save_device_config(self._config)
        return updated

    def get_all(self) -> Dict[str, DeviceSettings]:
        """Gibt alle Device-Einstellungen zurueck."""
        return dict(self._config)

    def remove(self, uid: str):
        """Entfernt ein Device aus der Konfiguration."""
        if uid in self._config:
            del self._config[uid]
            save_device_config(self._config)

    def get_multichannel(self) -> MultichannelConfig:
        """Gibt die Multi-Channel-Konfiguration zurueck."""
        return self._multichannel

    def update_multichannel(self, **kwargs) -> MultichannelConfig:
        """Aktualisiert die Multi-Channel-Konfiguration und speichert automatisch."""
        self._multichannel = self._multichannel.with_updates(**kwargs)
        save_multichannel_config(self._multichannel)
        return self._multichannel
