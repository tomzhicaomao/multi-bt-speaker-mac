"""
MenuBarApp — macOS menu bar widget for AudioRouterNow.

Phase 3+4+5: Steuert den nativen C-Helper über den Config-Socket.
Keine Python-Audio-Dependencies mehr (kein sounddevice, kein numpy).

Menu structure:
  AudioRouterNow
  ─────────────────────────
  Status: Active / Stopped
  ─────────────────────────
  System Audio → Audio Router
  ─────────────────────────
  OUTPUT DEVICES:
    [x] Komplete Audio 6 — Ch 1-2, Ch 5-6
    [ ] MacBook Pro Speakers — 2ch
    ...
  ─────────────────────────
  Help ▶
    What's running in the background…
    ─────────────────────────
    Open documentation
    Check for Updates…          ← Sparkle 2.9.3 (gebautes Bundle) / Browser-Fallback (Dev-Mode)
    ─────────────────────────
    Save Diagnostic Report…
    ─────────────────────────
    Uninstall AudioRouterNow…
  ─────────────────────────
  Quit
"""

import fcntl
import json
import logging
import os
import queue
import sys
import threading
import time
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, List

import rumps
from AppKit import NSEvent, NSSystemDefinedMask

def build_multichannel_apply_plan(mc_config, active_uids: List[str]) -> List[tuple]:
    """Build (uid, channel) pairs to (re-)apply after a reconfigure.

    The helper resets every output's mc_channel to 0 on (re)start, so the
    saved multichannel mapping must be re-sent whenever outputs are applied —
    otherwise the mapping only exists in the menu state and is lost on
    helper restart/reconfigure ("声道映射不生效").
    """
    if not mc_config.enabled:
        return []
    plan: List[tuple] = []
    mapped_uids = set(mc_config.channel_mapping.values())
    for ch, mapped_uid in mc_config.channel_mapping.items():
        plan.append((mapped_uid, int(ch)))
    # unmapped active devices must be explicitly reset to 0 (stale mapping)
    for uid in active_uids:
        if uid not in mapped_uids:
            plan.append((uid, 0))
    return plan


from audio_device_control import (
    set_default_output_device,
    set_default_system_output_device,
    get_device_supported_sample_rates,
    is_audio_router_default,
    SUPPORTED_SAMPLE_RATES,
    # P1: Event-driven Volume
    register_volume_listener,
    unregister_volume_listener,
    set_default_output_volume,
    set_muted,
    get_default_output_volume,
    get_default_output_muted,
    # W2-1: HW-Volume-Propagation beim Routing-Switch
    equalize_volume_after_switch,
)
from config import AppConfig, CONFIG_FILE, load_config, save_config
from device_manager import AudioDevice, DeviceManager
from health import HealthMonitor
from healer import Healer
import first_launch
from first_launch import DRIVER_INSTALL_PATH, is_driver_installed
from helper_client import CONFIG_SOCKET, HelperClient, OutputSpec
from device_config import DeviceConfigManager, DeviceSettings, MultichannelConfig
import diagnostic
import updater  # Sparkle 2.9.3 Auto-Updates

logger = logging.getLogger(__name__)

# Name des virtuellen Devices (muss mit HAL-Treiber uebereinstimmen)
AUDIO_ROUTER_DEVICE_NAME = "Audio Router"

# Donation
DONATION_URL = "https://www.buymeacoffee.com/mauriciomorkun"
DONATION_HINT_DELAY = 15

# Documentation
DOCUMENTATION_URL = "https://github.com/mauriciomorkun/AudioRouterNow#readme"

# Updates
RELEASES_URL = "https://github.com/mauriciomorkun/AudioRouterNow/releases"

# Single-instance lock
_LOCK_DIR = Path.home() / ".audiorouter"
_LOCK_FILE = _LOCK_DIR / "audiorouter.lock"
_lock_fd = None

# P3: coreaudiod-Watchdog — Flag-Datei geschrieben vom C Helper bei CPU-Spin >90% >5s
_SPIN_FLAG_PATH = Path.home() / ".audiorouter" / "coreaudiod_spin.flag"


class AudioRouterApp(rumps.App):
    """Hauptanwendung — Menu-Bar UI, steuert den Helper über Socket."""

    def __init__(self):
        super().__init__("🔇", quit_button=None)

        # Konfiguration laden
        self._config: AppConfig = load_config()

        # Aktive Device-Namen + ChannelOffsets (aus Config)
        self._active_device_names: set = set(self._config.output_device_names)
        # H5: In der Config gespeicherte Outputs, die beim aktuellen Scan NICHT
        # gefunden wurden (Stale-Config). Wird im Menue ausgegraut angezeigt und
        # bei Hot-Plug neu berechnet. Immer disjunkt zu _active_device_names.
        self._unavailable_devices: set = set()
        self._device_offsets: Dict[str, List[int]] = {
            k: list(v) for k, v in self._config.output_device_offsets.items()
        }

        # Komponenten
        self._helper = HelperClient()
        self._device_manager = DeviceManager(on_devices_changed=self._on_devices_changed)
        # Multi-BT-Speaker: Per-Device-Einstellungen (delay, channel, crossover)
        self._device_config = DeviceConfigManager()

        # Menu-Items
        self._status_item = rumps.MenuItem("Stopped")
        self._status_item.set_callback(None)

        self._switch_audio_btn = rumps.MenuItem(
            "系统音频 → 音频路由器", callback=self._switch_system_audio
        )

        self._output_header = rumps.MenuItem("输出设备：")
        self._output_header.set_callback(None)

        self._quit_btn = rumps.MenuItem("退出", callback=self._quit_app)

        # Help-Untermenü (None als Separator — konsistent mit _build_menu)
        self._help_menu = rumps.MenuItem("帮助")
        self._help_menu.update([
            rumps.MenuItem("状态指南", callback=self._show_status_guide),
            None,
            rumps.MenuItem("后台运行内容…", callback=self._show_background_info),
            None,
            rumps.MenuItem("打开文档", callback=self._open_documentation),
            rumps.MenuItem("检查更新…", callback=self._check_for_updates),
            None,
            rumps.MenuItem("保存诊断报告…", callback=self._save_diagnostic_report),
            None,
            rumps.MenuItem("卸载 AudioRouterNow…", callback=self._uninstall),
        ])

        self._donation_btn = rumps.MenuItem(
            "支持 AudioRouterNow", callback=self._open_donation
        )
        self._donation_footer = rumps.MenuItem("由 Mauricio 用心打造 — 永久免费")
        self._donation_footer.set_callback(None)

        self._device_menu_items: Dict[str, rumps.MenuItem] = {}

        # Thread-safe Update-Flags
        self._device_update_pending: bool = False
        self._donation_hint_at: float | None = None
        self._helper_alive: bool = False
        self._needs_reconfigure: bool = False  # set when set_outputs gets not_ready
        self._reconfigure_attempts: int = 0  # Fix-3: Retry-Zähler mit Backoff
        self._coreaudiod_spin_detected: bool = False  # P3: Flag für Watchdog-Trip-Dialog

        # K2: Thread-safe pending actions (consumed on main thread via UI timer)
        self._pending_notifications: list = []  # list of (title, message) tuples
        self._pending_notifications_lock = threading.Lock()
        self._needs_reconnect_autostart: bool = False

        # Status-Zeile: letzter (title, action_key)-Wert zum Flacker-Schutz
        self._last_status_cache = (None, None)

        # H4: Reconcile-Grace — Drift muss 3 Polls in Folge bestehen, bevor
        # die interne Auswahl korrigiert/persistiert wird (transiente Helper-
        # Zustaende direkt nach set_outputs sollen nicht persistieren).
        self._reconcile_drift_count: int = 0

        # N3: Bereits notifizierte Circuit-Breaker-Trips (uid, ch_offset).
        self._notified_trips: set = set()

        # M5: Health-Startup-Grace — in den ersten 3 Poll-Iterationen wird
        # kein "critical" gemeldet (Helper/SHM brauchen beim Start kurz).
        self._initial_health_grace: int = 3

        # M4: Media-Key-Volume-Queue — serialisiert Volume-Aenderungen in
        # EINEM Worker-Thread statt einem Thread pro Tastendruck (verhindert
        # Races bei schnellen Key-Repeats).
        self._volume_queue = queue.Queue()
        self._volume_worker = threading.Thread(
            target=self._volume_worker_loop, daemon=True, name="volume-worker")
        self._volume_worker.start()

        # P8: Zentraler Status-Cache. Der health-poll-Loop (200ms) ruft ohnehin
        # regelmaessig get_status auf — andere Stellen (_compute_status,
        # _process_pending_updates) lesen den Cache statt eigene Socket-Connects
        # zu oeffnen. Dict-Zuweisung ist GIL-atomar; kein zusaetzliches Lock noetig.
        self._status_cache: dict | None = None
        self._status_cache_ts: float = 0.0

        # H-8: is_audio_router_default() (synchroner CoreAudio-Call) wird vom
        # health-poll-Thread (200ms, NICHT Main-Thread) gecacht. _compute_status()
        # liest nur den Cache — kein Mach-IPC auf dem 0.5s-UI-Timer-Tick.
        self._router_is_default: bool = False

        # Main-thread UI-Timer
        self._ui_timer = rumps.Timer(self._process_pending_updates, 0.5)
        self._ui_timer.start()

        # NSPopover-Migration (Option B) — additiver Feature-Flag-Hybrid.
        # Default True → NSStackView-Popover (bleibt nach Klicks offen).
        # Bei False → klassisches NSMenu (Fallback). Nach Runloop-Start wird ein
        # One-shot-Timer ausgeloest, der den NSPopover installiert (das StatusItem
        # existiert erst nach rumps' run() → initializeStatusBar). Starke Referenz
        # auf das Popover-Objekt verhindert PyObjC-GC-Crash (dieselbe Lehre wie
        # self._updater / self._media_key_monitor).
        self._use_popover = bool(self._config.use_popover_menu)
        self._status_popover = None
        if self._use_popover:
            self._popover_install_timer = rumps.Timer(self._install_popover, 0.1)
            self._popover_install_timer.start()

        # P1: Event-driven Volume — CoreAudio Property-Listener statt
        # osascript-Polling. Der Listener feuert bei jeder Lautstaerke-Aenderung
        # des Standard-Ausgabegeraets; ein periodischer Poll-Thread entfaellt.
        try:
            register_volume_listener(self._on_volume_changed)
        except Exception as e:
            logger.debug("Volume-Listener konnte nicht registriert werden: %s", e)

        # Tranche A: Health-Monitor
        self._health_monitor = HealthMonitor()
        self._health_level: str = "healthy"   # GIL-atomare Zuweisung reicht
        self._health_poll_stop = threading.Event()
        self._health_poll_thread = threading.Thread(
            target=self._health_poll_loop, name="health-poll", daemon=True)
        self._health_poll_thread.start()

        # Tranche B: Healer (Safe-Take-aware)
        self._healer = Healer(
            helper_client=self._helper,
            safe_take_getter=lambda: getattr(self._config, 'safe_take_mode', False)
        )

        # W2-2: Set der zuletzt an den Helper gesendeten Output-Keys
        # (uid, ch_offset). Wird in _apply_active_outputs verglichen, um ein
        # ADD zu erkennen und den Healer ein Karenzfenster setzen zu lassen.
        self._applied_output_keys: set = set()

        # P10: Treiber-ABI-Version gegen App-Erwartung pruefen (einmalig beim
        # Start gecacht — kein File-Read pro Status-Tick). Bei Mismatch zeigt
        # _compute_status eine "Driver update required"-Zeile.
        try:
            self._driver_abi_ok = first_launch.driver_abi_matches()
            if not self._driver_abi_ok:
                logger.warning(
                    "Driver-ABI-Mismatch: installiert=%s, erwartet=%d",
                    first_launch.get_installed_driver_abi_version(),
                    first_launch.APP_EXPECTED_ABI_VERSION,
                )
        except Exception as e:
            logger.debug("ABI-Check fehlgeschlagen: %s", e)
            self._driver_abi_ok = True  # fail-open: keine Falsch-Alarme

        # Sparkle Auto-Updater (degradiert im Dev-Mode sauber).
        # Starke Referenz als self._updater halten — sonst GC-Absturz.
        self._updater = updater.SparkleUpdater()
        if self._updater.start():
            logger.info("Sparkle Auto-Updater aktiv")
        else:
            logger.info("Sparkle nicht aktiv — Browser-Fallback fuer Updates")

        # Komponenten starten
        self._device_manager.start()

        # Helper starten (falls noch nicht via launchd aktiv)
        helper_ok = self._helper.ensure_running()
        if not helper_ok:
            logger.error("Helper konnte nicht gestartet werden")
            rumps.alert(
                title="AudioRouterNow — Helper 错误",
                message=(
                    "音频路由助手无法启动。\n\n"
                    "请重新安装 AudioRouterNow。"
                ),
            )

        # Tranche B: Safe-Take State nach Helper-Start synchronisieren
        if self._config.safe_take_mode:
            self._helper.set_safe_take(True)

        # Menu aufbauen + Outputs wiederherstellen
        self._restore_saved_outputs()
        self._auto_start_if_configured()

        # Media Key Interceptor — fängt Volume-Tasten ab und verarbeitet
        # sie manuell via CoreAudio. Keyboard-Volume-Keys erreichen virtuelle
        # HAL-Devices (wie Audio Router) nicht direkt — dieser Interceptor
        # überbrückt die Lücke ohne Accessibility-Permissions.
        self._media_key_monitor = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            NSSystemDefinedMask, self._handle_media_key
        )

        # First-Run Wizard (einmalig nach Installation)
        # Fortschritts-Fenster schließen (blieb nach Treiber-Install offen)
        first_launch.close_active_progress_window()
        if not self._config.onboarding_done:
            from onboarding import run_first_run_wizard
            run_first_run_wizard(self, self._config)
            save_config(self._config)  # onboarding_done=True persistieren

    # ------------------------------------------------------------------
    # Menu building
    # ------------------------------------------------------------------

    @staticmethod
    def _format_sample_rate(sr: int) -> str:
        """N5: Einheitliche kHz-Formatierung (44.1 kHz / 48 kHz / …)."""
        if sr % 1000 == 0:
            return f"{sr // 1000} kHz"
        return f"{sr / 1000:.1f} kHz"

    def _build_menu(self):
        self.menu.clear()

        items = [
            self._status_item,
            None,
            self._switch_audio_btn,
            None,
            self._output_header,
        ]

        devices = self._device_manager.get_output_devices()
        self._device_menu_items.clear()

        for device in sorted(devices, key=lambda d: d.name):
            item = self._make_device_menu_item(device)
            self._device_menu_items[device.name] = item
            items.append(item)

        if not devices:
            no_dev = rumps.MenuItem("  （未找到设备）")
            no_dev.set_callback(None)
            items.append(no_dev)

        # H5: Unavailable devices (stale config) — shown greyed out, not clickable.
        # set_callback(None) macht den MenuItem nicht-klickbar (konsistent mit
        # _status_item / _output_header).
        for missing in sorted(self._unavailable_devices):
            mi = rumps.MenuItem(f"⚠  {missing} — 不可用")
            mi.set_callback(None)
            items.append(mi)

        # Sample Rate Sektion
        items.append(None)
        sr_header = rumps.MenuItem("采样率：")
        sr_header.set_callback(None)
        items.append(sr_header)

        auto_mark = "[x]" if self._config.auto_sample_rate else "[ ]"
        auto_item = rumps.MenuItem(
            f"{auto_mark}  自动",
            callback=self._toggle_auto_sample_rate,
        )
        items.append(auto_item)

        current_sr = self._config.sample_rate
        for rate in SUPPORTED_SAMPLE_RATES:
            mark = "[x]" if (not self._config.auto_sample_rate and rate == current_sr) else "[ ]"
            label = f"{mark}  {self._format_sample_rate(rate)}"
            sr_item = rumps.MenuItem(
                label,
                callback=lambda sender, r=rate: self._set_sample_rate(r),
            )
            items.append(sr_item)

        # Tranche B: Safe-Take-Modus
        safe_mark = "[x]" if self._config.safe_take_mode else "[ ]"
        safe_item = rumps.MenuItem(
            f"{safe_mark}  安全模式（无自动修复）",
            callback=self._toggle_safe_take,
        )

        items += [
            None,
            safe_item,
            None,
            rumps.MenuItem("测试所有音调 (440Hz)", callback=self._test_all_tones),
            None,
            self._help_menu,
            None,
            self._donation_btn,
            self._donation_footer,
            None,
            self._quit_btn,
        ]

        self.menu = items

    def _make_device_menu_item(self, device: AudioDevice) -> rumps.MenuItem:
        is_active = device.name in self._active_device_names

        if device.max_output_channels <= 2:
            checkmark = "[x]" if is_active else "[ ]"
            title = f"{checkmark}  {device.name} — {device.max_output_channels}ch"
            item = rumps.MenuItem(
                title,
                callback=lambda sender, d=device: self._toggle_device(sender, d),
            )
            # Multi-BT-Speaker: Per-Device Submenus for active devices
            if is_active:
                self._add_device_submenus(item, device)
            return item

        # Multi-channel: Submenu für Channel-Paare
        active_offsets = self._device_offsets.get(device.name, [])
        checkmark = "[x]" if is_active and active_offsets else "[ ]"

        if is_active and active_offsets:
            pairs_str = ", ".join(f"Ch {o + 1}-{o + 2}" for o in sorted(active_offsets))
            title = f"{checkmark}  {device.name} — {pairs_str}"
        else:
            title = f"{checkmark}  {device.name} — {device.max_output_channels}ch"

        item = rumps.MenuItem(
            title,
            callback=lambda sender, d=device: self._toggle_device(sender, d),
        )

        num_pairs = device.max_output_channels // 2
        for pair_idx in range(num_pairs):
            offset = pair_idx * 2
            pair_label = f"Ch {offset + 1}-{offset + 2}"
            selected = (offset in active_offsets) and is_active
            pair_mark = "[x]" if selected else "[ ]"
            sub_item = rumps.MenuItem(
                f"{pair_mark}  {pair_label}",
                callback=lambda sender, d=device, o=offset: self._toggle_channel_pair(sender, d, o),
            )
            item[pair_label] = sub_item

        # Multi-BT-Speaker: Per-Device Submenus for active devices
        if is_active:
            self._add_device_submenus(item, device)

        return item

    # ------------------------------------------------------------------
    # Multi-BT-Speaker: Per-Device Submenus (Delay, Channel, Crossover, Test)
    # ------------------------------------------------------------------

    def _add_device_submenus(self, item: rumps.MenuItem, device: AudioDevice):
        """Fuegt Delay, Channel-Route, Crossover und Test-Tone Submenus hinzu."""
        uid = device.uid
        cfg = self._device_config.get(uid)

        # Separator
        sep = rumps.MenuItem("─" * 30)
        sep.set_callback(None)
        item["__sep1__"] = sep

        # Delay Submenu
        delay_menu = rumps.MenuItem("延迟")
        delay_menu.set_callback(None)
        for ms in [0, 50, 100, 150, 200, 250, 300, 400, 500]:
            mark = "[x]" if cfg.delay_ms == ms else "[ ]"
            delay_item = rumps.MenuItem(
                f"{mark}  {ms}ms",
                callback=lambda sender, d=uid, v=ms: self._set_device_delay(sender, d, v),
            )
            delay_menu[f"delay_{ms}"] = delay_item
        item["delay"] = delay_menu

        # Channel Route Submenu
        route_menu = rumps.MenuItem("声道")
        route_menu.set_callback(None)
        for route, label in [("stereo", "立体声"), ("left", "左声道"), ("right", "右声道"), ("mono", "单声道")]:
            mark = "[x]" if cfg.channel_route == route else "[ ]"
            route_item = rumps.MenuItem(
                f"{mark}  {label}",
                callback=lambda sender, d=uid, r=route: self._set_device_channel(sender, d, r),
            )
            route_menu[f"route_{route}"] = route_item
        item["channel"] = route_menu

        # Crossover Submenu
        xover_menu = rumps.MenuItem("分频")
        xover_menu.set_callback(None)
        for xt, label in [("full", "全频"), ("lowpass", "低通"), ("highpass", "高通")]:
            mark = "[x]" if cfg.crossover == xt else "[ ]"
            xover_item = rumps.MenuItem(
                f"{mark}  {label}",
                callback=lambda sender, d=uid, t=xt: self._set_device_crossover(sender, d, t),
            )
            xover_menu[f"xover_{xt}"] = xover_item
        item["crossover"] = xover_menu

        # Test Tone
        sep2 = rumps.MenuItem("─" * 30)
        sep2.set_callback(None)
        item["__sep2__"] = sep2
        test_item = rumps.MenuItem(
            "测试音调 (440Hz, 2秒)",
            callback=lambda sender, d=uid: self._play_test_tone(sender, d),
        )
        item["test_tone"] = test_item

    def _set_device_delay(self, sender, uid: str, delay_ms: int):
        """Setzt die Delay-Kompensation fuer ein Device."""
        self._device_config.update(uid, delay_ms=delay_ms)
        self._helper.set_delay(uid, delay_ms)
        self._refresh_view()

    def _set_device_channel(self, sender, uid: str, route: str):
        """Setzt die Kanal-Route fuer ein Device."""
        self._device_config.update(uid, channel_route=route)
        self._helper.set_channel_route(uid, route)
        self._refresh_view()

    def _set_device_crossover(self, sender, uid: str, crossover_type: str):
        """Setzt den Crossover-Filter fuer ein Device."""
        cfg = self._device_config.get(uid)
        self._device_config.update(uid, crossover=crossover_type)
        self._helper.set_crossover(uid, crossover_type, cfg.crossover_freq_hz)
        self._refresh_view()

    def _build_device_submenu_children(self, uid, cfg):
        """Build submenu Row objects for a device (delay, channel, crossover, test tone)."""
        from popover_menu import Row  # noqa: PLC0415 (lazy) — called from build_rows scope
        children = []
        mc_config = self._device_config.get_multichannel()

        # Delay submenu
        delay_items = []
        for ms in [0, 50, 100, 150, 200, 250, 300, 400, 500]:
            delay_items.append(Row(
                f"{ms}ms",
                checked=(cfg.delay_ms == ms),
                callback=lambda s, d=uid, v=ms: self._set_device_delay(s, d, v)
            ))
        children.append(Row("延迟", kind="header"))
        children.extend(delay_items)

        # Channel Route submenu
        channel_items = []
        for route, label in [("stereo", "立体声"), ("left", "左声道"),
                              ("right", "右声道"), ("mono", "单声道")]:
            channel_items.append(Row(
                label,
                checked=(cfg.channel_route == route),
                callback=lambda s, d=uid, r=route: self._set_device_channel(s, d, r)
            ))

        children.append(Row("声道", kind="header"))
        children.extend(channel_items)

        # Multi-Channel mapping submenu (when enabled)
        if mc_config.enabled:
            channel_names = {
                1: "前左", 2: "前右", 3: "中置",
                4: "低音炮", 5: "后左", 6: "后右",
                7: "侧左", 8: "侧右",
            }
            if mc_config.layout == "5.1":
                available = [1, 2, 3, 4, 5, 6]
            else:
                available = [1, 2, 3, 4, 5, 6, 7, 8]

            # Find this device's current mapping
            current_ch = None
            for ch_num, device_uid in mc_config.channel_mapping.items():
                if device_uid == uid:
                    current_ch = ch_num
                    break

            # Build reverse lookup: channel -> other device uid
            ch_owner = dict(mc_config.channel_mapping)

            children.append(Row("声道映射", kind="header"))
            for ch in available:
                ch_label = channel_names.get(ch, f"声道 {ch}")
                owner = ch_owner.get(ch)
                is_mine = (ch == current_ch)
                is_taken = (owner is not None and not is_mine)

                if is_taken:
                    # Greyed out — show which device owns it
                    other_name = self._device_config.get(owner).name or owner
                    children.append(Row(
                        f"{ch_label}  ({other_name})",
                        checked=False,
                        enabled=False,
                    ))
                else:
                    children.append(Row(
                        ch_label,
                        checked=is_mine,
                        callback=lambda s, d=uid, c=ch: self._set_channel_mapping(d, c),
                    ))

            # Unmap option
            if current_ch is not None:
                children.append(Row("取消映射", callback=lambda s, d=uid: self._set_channel_mapping(d, None)))

        # Crossover submenu
        crossover_items = []
        for xt, label in [("full", "全频"), ("lowpass", "低通"), ("highpass", "高通")]:
            crossover_items.append(Row(
                label,
                checked=(cfg.crossover == xt),
                callback=lambda s, d=uid, t=xt: self._set_device_crossover(s, d, t)
            ))
        children.append(Row("分频", kind="header"))
        children.extend(crossover_items)

        # Test Tone
        children.append(Row(
            "测试音调",
            callback=lambda s, d=uid: self._play_test_tone(s, d)
        ))

        return children

    def _play_test_tone(self, sender, uid: str):
        """Spielt einen Test-Ton auf dem angegebenen Device."""
        self._helper.test_tone(uid, freq_hz=440, duration_ms=2000)

    def _test_all_tones(self, sender):
        """Spielt Test-Ton auf allen aktiven Devices."""
        self._helper.test_tone("", freq_hz=440, duration_ms=2000)

    # ------------------------------------------------------------------
    # Multi-Channel Configuration (5.1/7.1 surround routing)
    # ------------------------------------------------------------------

    def _toggle_multichannel(self, sender):
        """Toggle multi-channel mode on/off."""
        config = self._device_config.get_multichannel()
        if config.enabled:
            # Disable: clear all mappings
            self._device_config.update_multichannel(enabled=False, channel_mapping={})
        else:
            self._device_config.update_multichannel(enabled=True)
        self._refresh_view()

    def _cycle_channel_mapping(self, device_uid: str):
        """Cycle through channel mapping for a device: FL→FR→C→LFE→SL→SR→none→FL..."""
        mc_config = self._device_config.get_multichannel()
        if not mc_config.enabled:
            return

        # Find current mapping
        current_ch = None
        for ch, uid in mc_config.channel_mapping.items():
            if uid == device_uid:
                current_ch = ch
                break

        # Define channel cycle order
        channels = [1, 2, 3, 4, 5, 6]  # FL, FR, C, LFE, SL, SR

        # Find next available channel
        used = set(mc_config.channel_mapping.keys())
        if current_ch is not None:
            # Remove current mapping first
            idx = channels.index(current_ch) if current_ch in channels else -1
            # Find next channel not used by others
            for i in range(1, len(channels) + 1):
                next_ch = channels[(idx + i) % len(channels)]
                if next_ch not in used or next_ch == current_ch:
                    new_ch = next_ch
                    break
            else:
                new_ch = None  # All channels used
        else:
            # No current mapping, find first available
            new_ch = None
            for ch in channels:
                if ch not in used:
                    new_ch = ch
                    break

        # Update mapping
        new_mapping = dict(mc_config.channel_mapping)
        if current_ch is not None:
            del new_mapping[current_ch]
        if new_ch is not None:
            new_mapping[new_ch] = device_uid

        self._device_config.update_multichannel(channel_mapping=new_mapping)

        # Also send to Helper
        self._helper.set_multichannel(device_uid, new_ch or 0)
        self._refresh_view()


    def _get_device_name(self, uid: str) -> str:
        """Get display name for a device UID."""
        devices = self._device_manager.get_output_devices()
        for d in devices:
            if d.uid == uid:
                return d.name
        return uid if uid else "(未映射)"

    def _set_channel_mapping(self, device_uid: str, channel: int | None):
        """Directly set (or clear) the multichannel mapping for a device.

        channel=None removes the mapping (unmap).
        """
        mc_config = self._device_config.get_multichannel()
        new_mapping = dict(mc_config.channel_mapping)

        # Remove this device's existing mapping (if any)
        old_ch = None
        for ch, uid in new_mapping.items():
            if uid == device_uid:
                old_ch = ch
                break
        if old_ch is not None:
            del new_mapping[old_ch]

        # Set new mapping
        if channel is not None:
            new_mapping[channel] = device_uid

        self._device_config.update_multichannel(channel_mapping=new_mapping)

        # Send command to Helper daemon so audio routing actually changes
        self._helper.set_multichannel(device_uid, channel or 0)
        self._refresh_view()

    # ------------------------------------------------------------------
    # NSPopover-Migration (Option B) — additiv, hinter use_popover_menu-Flag
    # ------------------------------------------------------------------

    def _install_popover(self, timer):
        """One-shot: installiert den NSPopover NACH Runloop-Start.

        rumps.App.run() blockiert; das NSStatusItem (self._nsapp.nsstatusitem)
        existiert erst nach initializeStatusBar(). Der 0.1s-Timer feuert garantiert
        nach Runloop-Start auf dem Main-Thread — dann ist der StatusItem-Button
        verfuegbar und kann als Popover-Anchor + Klick-Target dienen."""
        timer.stop()
        try:
            from popover_menu import StatusPopover  # noqa: PLC0415 (lazy)
            self._status_popover = StatusPopover.alloc().initWithApp_(self)  # STARKE Ref
            logger.info("NSPopover-Modus aktiv — StatusItem-Klick zeigt Popover")
        except Exception as exc:  # noqa: BLE001 — Fallback auf NSMenu
            logger.error("NSPopover-Installation fehlgeschlagen, Fallback NSMenu: %s",
                         exc, exc_info=True)
            self._use_popover = False
            self._status_popover = None
            # NSMenu als Fallback aufbauen (Popover-Modus hatte es uebersprungen).
            self._build_menu()

    def build_rows(self):
        """Simplified menu for Popover mode."""
        from popover_menu import Row  # noqa: PLC0415 (lazy)

        rows = []

        # 1. Status
        title, action_key = self._last_status_cache
        if title is None:
            title, action_key = self._compute_status()
        if action_key is None:
            rows.append(Row(title or "", kind="status"))
        else:
            rows.append(Row(title or "", kind="status", callback=self._status_action))

        rows.append(Row(kind="separator"))

        # 2. System Audio switch
        rows.append(Row("系统音频 → 音频路由器",
                        kind="action", callback=self._switch_system_audio))
        rows.append(Row(kind="separator"))

        # 3. 5.1 Channel Mapping (when enabled)
        mc_config = self._device_config.get_multichannel()
        rows.append(Row("🔊 5.1 声道路由",
                        checked=mc_config.enabled,
                        callback=self._toggle_multichannel))

        rows.append(Row(kind="separator"))

        # 4. OUTPUT DEVICES (the core toggle section)
        rows.append(Row("输出设备（点击勾选）：", kind="header"))
        devices = self._device_manager.get_output_devices()

        for device in sorted(devices, key=lambda d: d.name):
            is_active = device.name in self._active_device_names
            children = []
            if is_active:
                uid = device.uid
                cfg = self._device_config.get(uid)
                children = self._build_device_submenu_children(uid, cfg)

            check = "✓" if is_active else "○"
            rows.append(Row(
                f"{check} {device.name}",
                checked=is_active,
                callback=lambda s, d=device: self._toggle_device(s, d),
                children=children,
            ))

        if not devices:
            rows.append(Row("（未找到设备）", enabled=False))

        for missing in sorted(self._unavailable_devices):
            rows.append(Row(f"⚠ {missing} — 不可用", enabled=False))

        rows.append(Row(kind="separator"))

        # 5. Quick actions
        rows.append(Row("⏱ 重置所有延迟为 0",
                        kind="action", callback=self._reset_all_delays))
        rows.append(Row("🔊 自动延迟校准…",
                        kind="action", callback=self._run_calibration))
        rows.append(Row("退出", kind="action", callback=self._quit_app))

        return rows

    def _reset_all_delays(self, sender):
        """Reset all device delays to 0ms."""
        status = self._helper.get_status()
        if status is None:
            rumps.alert(title="重置延迟", message="Helper 未运行。")
            return
        active = status.get("active", [])
        if not active:
            rumps.alert(title="重置延迟", message="没有活跃的输出设备。")
            return
        for d in active:
            uid = d["uid"]
            self._helper.set_delay(uid, 0)
            self._device_config.update(uid, delay_ms=0)
        self._refresh_view()
        rumps.alert(title="已重置", message=f"已将 {len(active)} 个设备的延迟重置为 0ms。")

    def _run_calibration(self, sender):
        """Run automatic delay calibration via microphone (subprocess → system Python)."""
        if getattr(self, "_calibration_running", False):
            return

        # Check Helper
        status = self._helper.get_status()
        if status is None:
            rumps.alert(title="自动校准", message="Helper 未运行，无法校准。")
            return

        active = status.get("active", [])
        if len(active) < 2:
            rumps.alert(
                title="自动校准",
                message="需要至少 2 个活跃输出设备才能进行校准。\n\n请先勾选多个蓝牙音箱。",
            )
            return

        # Find the CLI script (next to the frozen app or in engine/)
        import subprocess
        if getattr(sys, "frozen", False):
            script_dir = os.path.join(sys._MEIPASS)
        else:
            script_dir = os.path.dirname(os.path.abspath(__file__))
        cli_script = os.path.join(script_dir, "run_calibration_cli.py")

        # If not bundled, try the engine directory
        if not os.path.exists(cli_script):
            cli_script = os.path.join(os.path.dirname(__file__), "run_calibration_cli.py")
        if not os.path.exists(cli_script):
            rumps.alert(title="自动校准", message="校准脚本未找到。")
            return

        # Auth token
        token_path = os.path.expanduser("~/.audiorouter/helper.token")
        token = ""
        try:
            with open(token_path) as f:
                token = f.read().strip()
        except Exception:
            pass

        sock_path = os.path.expanduser("~/.audiorouter/audiorouter.config.sock")
        all_uids = [d["uid"] for d in active]
        devices = self._device_manager.get_output_devices()

        self._calibration_running = True

        # Reset all delays to 0 before calibration (clean baseline)
        for uid in all_uids:
            self._helper.set_delay(uid, 0)
            self._device_config.update(uid, delay_ms=0)
        # Store results for Timer callback (must be mutable container for closure)
        _cal_result = {"data": None, "error": None}

        def _calibrate():
            try:
                cmd = [
                    "/usr/local/bin/python3", cli_script,
                    "--socket", sock_path,
                    "--token", token,
                    "--uids", *all_uids,
                    "--num-measurements", "3",
                ]
                logger.info("Starting calibration: %s", " ".join(cmd))
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                logger.info("Calibration done (rc=%d), stderr=%s", proc.returncode,
                            proc.stderr[:300] if proc.stderr else "none")

                if proc.returncode != 0:
                    _cal_result["error"] = proc.stderr.strip() or proc.stdout.strip() or "未知错误"
                else:
                    _cal_result["data"] = json.loads(proc.stdout.strip())
            except subprocess.TimeoutExpired:
                _cal_result["error"] = "校准超过 2 分钟未完成"
            except Exception as e:
                logger.exception("Calibration error")
                _cal_result["error"] = str(e)

        # Run calibration in background thread
        cal_thread = threading.Thread(target=_calibrate, daemon=True)
        cal_thread.start()

        # Poll from main thread via rumps.Timer (runs on main run loop)
        def _poll_calibration(timer):
            if cal_thread.is_alive():
                return  # still running
            timer.stop()
            self._calibration_running = False
            if _cal_result["error"]:
                rumps.alert(title="校准失败", message=_cal_result["error"][:500])
            elif _cal_result["data"]:
                self._show_calibration_cli_results(
                    _cal_result["data"], devices)

        rumps.Timer(_poll_calibration, 1.0).start()


    def _show_calibration_results(self, report, engine):
        """Show calibration results and optionally apply."""
        from calibration import CalibrationReport  # noqa: PLC0415

        if report.error:
            rumps.alert(title="校准失败", message=report.error)
            return

        if not report.results:
            rumps.alert(title="校准完成", message="未检测到有效的延迟差异。")
            return

        # Build result message
        lines = [f"参考音箱: {report.reference_name}", ""]
        for uid, result in report.results.items():
            lines.append(f"  {result.name}:")
            lines.append(f"    相对延迟: {result.relative_delay_ms:.1f} ms")
            lines.append(f"    推荐补偿: {result.recommended_delay_ms} ms")
            lines.append(f"    置信度: {result.confidence:.0%}")
            lines.append("")

        lines.append("是否应用推荐的延迟补偿值？")

        response = rumps.alert(
            title="校准结果",
            message="\n".join(lines),
            ok="应用",
            cancel="取消",
        )

        if response == 1:  # OK button
            for uid, result in report.results.items():
                self._device_config.update(uid, delay_ms=result.recommended_delay_ms)
                self._helper.set_delay(uid, result.recommended_delay_ms)
            self._refresh_view()
            rumps.alert(title="已应用", message="延迟补偿值已更新。")

    def _show_calibration_cli_results(self, result: dict, devices):
        """Show results from the CLI calibration subprocess."""
        if not result.get("success"):
            rumps.alert(title="校准失败", message=result.get("error", "未知错误"))
            return

        results = result.get("results", {})
        if not results:
            rumps.alert(title="校准完成", message="未检测到有效的延迟差异。")
            return

        slowest_uid = result.get("slowest_uid", result.get("fastest_uid", ""))
        slowest_name = slowest_uid
        for d in devices:
            if d.uid == slowest_uid:
                slowest_name = d.name
                break

        lines = [f"最慢音箱: {slowest_name}  (基准，延迟 = 0 ms)", ""]
        for uid, info in results.items():
            name = uid
            for d in devices:
                if d.uid == uid:
                    name = d.name
                    break
            rel = info.get("relative_delay_ms", 0)
            rec = info.get("recommended_delay_ms", 0)
            conf = info.get("confidence", 0)
            lines.append(f"  {name}:")
            lines.append(f"    相对延迟: {rel:.1f} ms")
            lines.append(f"    推荐补偿: {rec} ms")
            lines.append(f"    置信度: {conf:.0%}")
            lines.append("")
        lines.append("是否应用推荐的延迟补偿值？")

        response = rumps.alert(
            title="校准结果",
            message="\n".join(lines),
            ok="应用",
            cancel="取消",
        )
        if response == 1:
            for uid, info in results.items():
                rec = info.get("recommended_delay_ms", 0)
                self._device_config.update(uid, delay_ms=rec)
                self._helper.set_delay(uid, rec)
            self._refresh_view()
            rumps.alert(title="已应用", message="延迟补偿值已更新。")

    def _refresh_view(self):
        """Praesentations-Weiche: im Popover-Modus den Popover live aktualisieren
        (no-op wenn geschlossen), sonst das klassische NSMenu neu bauen.

        Ersetzt die bisherigen direkten _build_menu()-Aufrufe an den
        State-mutierenden Call-Sites. Laeuft stets auf dem Main-Thread
        (Toggle-Callbacks bzw. 0.5s-rumps.Timer) — derselbe K2-Pump, kein
        zweiter Refresh-Pfad."""
        if self._use_popover and self._status_popover is not None:
            self._status_popover.refresh()
        else:
            self._build_menu()

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    def _toggle_device(self, sender, device: AudioDevice):
        if device.name in self._active_device_names:
            self._active_device_names.discard(device.name)
            self._device_offsets.pop(device.name, None)
        else:
            self._active_device_names.add(device.name)
            if device.max_output_channels > 2:
                self._device_offsets[device.name] = [0]

        self._save_and_apply()
        self._refresh_view()

    def _toggle_channel_pair(self, sender, device: AudioDevice, offset: int):
        offsets = self._device_offsets.get(device.name, [])
        if offset in offsets:
            offsets = [o for o in offsets if o != offset]
        else:
            offsets = sorted(offsets + [offset])

        if offsets:
            self._device_offsets[device.name] = offsets
            self._active_device_names.add(device.name)
        else:
            self._device_offsets.pop(device.name, None)
            self._active_device_names.discard(device.name)

        self._save_and_apply()
        self._refresh_view()

    def _toggle_auto_sample_rate(self, sender):
        self._config.auto_sample_rate = not self._config.auto_sample_rate
        save_config(self._config)
        if self._config.auto_sample_rate:
            self._apply_best_sample_rate()
        self._refresh_view()

    def _toggle_safe_take(self, sender):
        self._config.safe_take_mode = not self._config.safe_take_mode
        save_config(self._config)
        self._helper.set_safe_take(self._config.safe_take_mode)
        logger.info("Safe-Take: %s", "aktiviert" if self._config.safe_take_mode else "deaktiviert")
        self._refresh_view()

    def _set_sample_rate(self, rate: int):
        self._config.auto_sample_rate = False
        self._config.sample_rate = rate
        save_config(self._config)
        resp = self._helper.set_sample_rate(rate)
        if not resp or not resp.get("ok"):
            err = resp.get("error", "unknown") if resp else "helper not reachable"
            rumps.alert(
                title="AudioRouterNow — 采样率",
                message=f"无法设置采样率：\n{err}",
            )
        self._refresh_view()

    def _apply_best_sample_rate(self):
        """Auto-Detection: beste gemeinsame SR aller aktiven Output-Devices."""
        if not self._config.auto_sample_rate:
            return
        devices = self._device_manager.get_output_devices()
        active = [d for d in devices if d.name in self._active_device_names]
        if not active:
            return
        # Bevorzugte Reihenfolge: hoechste zuerst
        preferred = [192000, 176400, 96000, 88200, 48000, 44100]
        device_rates = []
        for dev in active:
            rates = get_device_supported_sample_rates(dev.uid)
            device_rates.append(set(rates))
        # Beste gemeinsame Rate ermitteln
        best = None
        for rate in preferred:
            if all(rate in rates for rates in device_rates):
                best = rate
                break
        if best is None:
            # H3: Kein gemeinsamer Schnitt aller Geraete — statt blind 48 kHz
            # die Rate mit maximaler Abdeckung waehlen (meiste Geraete
            # unterstuetzen sie; bei Gleichstand gewinnt die hoehere Rate).
            coverage = {
                rate: sum(1 for rates in device_rates if rate in rates)
                for rate in preferred
            }
            best = max(preferred, key=lambda r: coverage[r])
            if coverage[best] == 0:
                best = 48000  # Sicherheitsnetz — sollte nie eintreten
            logger.warning(
                "Auto Sample-Rate: keine gemeinsame Rate aller %d Geraete — "
                "waehle %d Hz (unterstuetzt von %d/%d Geraeten)",
                len(active), best, coverage.get(best, 0), len(active),
            )
        # Fix 3c: Nur wenn sich die optimale SR wirklich von der aktuellen
        # Config-SR unterscheidet wird der Helper benachrichtigt. Sonst loest
        # set_sample_rate() unnoetig einen disruptiven SR-Reinit aller Outputs
        # aus (z.B. wenn nur die MacBook-Speaker entfernt werden, die optimale
        # gemeinsame SR sich dadurch aber nicht aendert).
        if best == self._config.sample_rate:
            logger.debug("Auto Sample-Rate: %d Hz unveraendert — kein Reinit", best)
            return
        self._config.sample_rate = best
        save_config(self._config)
        resp = self._helper.set_sample_rate(best)
        if resp and resp.get("ok"):
            logger.info(f"Auto Sample-Rate: {best} Hz")
        else:
            logger.warning(f"Auto Sample-Rate {best} Hz fehlgeschlagen: {resp}")

    def _propagate_hw_volume_on_switch(self, prev_level: float) -> None:
        """W2-1: Nach einem Routing-Switch die zuvor hoerbare HW-Lautstaerke
        (prev_level) auf das virtuelle Device sowie auf zu leise stehende
        physische Ziel-Outputs propagieren. prev_level MUSS vor dem Switch via
        get_default_output_volume() gelesen worden sein."""
        try:
            devices = self._device_manager.get_output_devices()
            name_to_uid = {d.name: d.uid for d in devices}
            target_uids = [
                name_to_uid[name]
                for name in self._active_device_names
                if name in name_to_uid
            ]
            equalize_volume_after_switch(prev_level, target_uids)
        except Exception as e:
            logger.debug("_propagate_hw_volume_on_switch Fehler: %s", e)

    def _switch_system_audio(self, sender):
        # W2-1: HW-Lautstaerke des AKTUELLEN (physischen) Defaults VOR dem Switch
        # lesen — danach ist der Default das virtuelle Device.
        prev_level = get_default_output_volume()
        success, error_msg = set_default_output_device(AUDIO_ROUTER_DEVICE_NAME)
        # System Output ebenfalls auf Audio Router setzen —
        # macOS Keyboard-Volume-Tasten folgen dem System Output.
        # Ohne diesen Schritt zeigt der HUD eine leere Lautstärke-Spur.
        set_default_system_output_device(AUDIO_ROUTER_DEVICE_NAME)
        if success:
            # W2-1: zuvor hoerbaren Pegel auf virtuelles Device + physische Ziele
            # propagieren (verhindert Stille auf eingefroren-leisen Outputs).
            self._propagate_hw_volume_on_switch(prev_level)
            rumps.notification(
                title="AudioRouterNow", subtitle="",
                message="系统音频已切换到'Audio Router'。",
            )
        else:
            rumps.alert(
                title="AudioRouterNow — 切换失败",
                message=f"无法切换系统音频：\n\n{error_msg}",
            )

    def _open_donation(self, sender):
        webbrowser.open(DONATION_URL)

    def _show_status_guide(self, sender):
        """Zeigt eine native NSAlert mit der Farb-Legende aller Icon-Zustände.

        Bewusst NSAlert statt rumps.alert(): NSAlert erlaubt einen fett gesetzten
        Titel (messageText) getrennt vom mehrzeiligen Erklärungstext
        (informativeText) und bringt die App via activateIgnoringOtherApps_ über
        alle anderen Fenster in den Fokus. Menü-Callbacks laufen bereits auf dem
        Main-Thread; der NSThread-Guard stellt das defensiv sicher, da NSAlert
        zwingend auf dem Main-Thread gezeigt werden muss.
        """
        informative_text = (
            "🟢  路由活跃\n"
            "    音频正在路由，所有选定设备工作正常。\n"
            "\n"
            "🟡  警告\n"
            "    • 就绪 — 等待音频播放\n"
            "    • 健康状态下降 — 输出恢复中\n"
            "\n"
            "🔴  错误 — 需要操作\n"
            "    • 需要更新驱动\n"
            "    • 未选择输出设备\n"
            "    • Audio Router 不是系统默认输出\n"
            "    • 路由失败 — 无活跃输出\n"
            "    • 健康状态危急 — 输出停滞\n"
            "\n"
            "────────────────────────────\n"
            "点击菜单栏图标查看当前状态详情。"
        )

        def _show_on_main_thread():
            try:
                from AppKit import NSAlert, NSApp  # noqa: PLC0415 (lazy import)

                alert = NSAlert.alloc().init()
                alert.setMessageText_("AudioRouterNow — 状态指南")
                alert.setInformativeText_(informative_text)
                alert.setAlertStyle_(1)  # NSInformationalAlertStyle
                alert.addButtonWithTitle_("OK")
                if NSApp() is not None:
                    NSApp().activateIgnoringOtherApps_(True)
                alert.runModal()
            except Exception as exc:  # noqa: BLE001 — Fallback auf rumps-Alert
                logger.warning("NSAlert Status Guide failed, falling back: %s", exc)
                rumps.alert(
                    title="AudioRouterNow — 状态指南",
                    message=informative_text,
                    ok="OK",
                )

        from Foundation import NSThread  # noqa: PLC0415 (lazy import)

        if NSThread.isMainThread():
            _show_on_main_thread()
        else:
            import objc  # noqa: PLC0415 (lazy import)

            objc.callOnMainThread(_show_on_main_thread)

    def _show_background_info(self, sender):
        """Zeigt einen Infodialog mit dynamischen System-/Routing-Daten."""
        # --- HAL Audio Driver ---
        try:
            driver_installed = is_driver_installed()
        except Exception:
            driver_installed = os.path.exists(str(DRIVER_INSTALL_PATH))
        driver_status = "已安装" if driver_installed else "未找到"

        # --- Helper Daemon ---
        proc = getattr(self._helper, "_proc", None)
        if proc is not None:
            helper_status = f"运行中 (PID {proc.pid})"
        elif self._helper_alive:
            helper_status = "运行中（外部管理）"
        else:
            helper_status = "未运行"

        # --- Audio Routing ---
        sr_str = self._format_sample_rate(self._config.sample_rate)

        names = sorted(self._active_device_names)
        if not names:
            outputs_str = "无"
        elif len(names) > 3:
            outputs_str = ", ".join(names[:3]) + ", …"
        else:
            outputs_str = ", ".join(names)

        # Latenz: ARN_RING_CAPACITY=16384 / 2 / 48000 * 1000 ≈ 171 ms
        latency_str = "≤ 171 ms（环形缓冲区）"

        message = (
            "HAL 音频驱动\n"
            f"  位置：{DRIVER_INSTALL_PATH}\n"
            f"  状态：{driver_status}\n"
            "\n"
            "辅助守护进程\n"
            f"  状态：{helper_status}\n"
            f"  Socket：{CONFIG_SOCKET}\n"
            "\n"
            "音频路由\n"
            f"  采样率：{sr_str}\n"
            f"  活跃输出：{outputs_str}\n"
            f"  预期延迟：{latency_str}\n"
            "\n"
            f"配置文件：{CONFIG_FILE}\n"
            "应用日志：~/.audiorouter/logs/audiorouter.log\n"
            "辅助日志：~/Library/Logs/AudioRouterNow/\n"
            "\n"
            "完整技术详情请打开文档\n"
            "（帮助 → 打开文档）。"
        )

        rumps.alert(
            title="AudioRouterNow — 后台运行内容",
            message=message,
            ok="关闭",
        )

    def _open_documentation(self, sender):
        import pathlib

        # Lokale DOKUMENTATION.md im Dev-Mode bevorzugen
        local_doc = pathlib.Path(__file__).parent.parent / "DOKUMENTATION.md"
        if local_doc.exists():
            import subprocess
            subprocess.run(["open", str(local_doc)])
        else:
            webbrowser.open(DOCUMENTATION_URL)

    def _check_for_updates(self, sender):
        """Update-Prüfung via Sparkle 2.9.3 (gebautes Bundle) oder Browser-Fallback.

        Im gebauten .app-Bundle: Sparkle zeigt native Update-UI (Versionsvergleich,
        Release-Notes, Ein-Klick-Install). Im Dev-Mode (kein Sparkle.framework):
        Browser-Fallback auf GitHub-Releases. rumps.alert() gibt 1 zurück wenn
        OK geklickt, 0 bei Cancel.
        """
        # Sparkle-Pfad (gebautes Bundle): native Update-UI
        updater_obj = getattr(self, "_updater", None)
        if updater_obj is not None and updater_obj.check_for_updates():
            return
        # Browser-Fallback (Dev-Mode oder Sparkle nicht verfuegbar)
        from version import APP_VERSION  # noqa: PLC0415 (lazy import — version.py in hiddenimports)
        response = rumps.alert(
            title="检查更新",
            message=(
                f"当前版本：AudioRouterNow v{APP_VERSION}\n\n"
                "点击确定打开 GitHub Releases 页面检查是否有新版本。"
            ),
            ok="打开 GitHub Releases",
            cancel="取消",
        )
        if response:
            try:
                webbrowser.open(RELEASES_URL)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not open browser for updates: %s", exc)
                rumps.alert(
                    title="无法打开浏览器",
                    message=(
                        f"请手动访问：\n{RELEASES_URL}"
                    ),
                    ok="确定",
                )

    def _save_diagnostic_report(self, sender):
        """Generiert Diagnostic Report im Hintergrund und öffnet Mail.app.

        Läuft in einem Thread — der Main-Thread (rumps/AppKit) blockiert nicht,
        auch wenn sysctl, Disk-Read oder osascript langsam antworten.
        """
        def _run():
            try:
                path = diagnostic.generate_report(self._helper)
            except Exception as exc:
                # K2: kein rumps.notification aus Background-Thread — enqueuen
                self._enqueue_notification(
                    "AudioRouterNow — 诊断报告",
                    f"无法生成报告：{exc}",
                )
                return

            mail_ok = diagnostic.open_mail_with_report(path)
            if mail_ok:
                self._enqueue_notification(
                    "AudioRouterNow",
                    "诊断报告已就绪 — 邮件已打开，"
                    "请描述您的问题并点击发送。",
                )
            else:
                # Fallback: Datei im Finder markieren + Notification mit Anweisung
                diagnostic.reveal_in_finder(path)
                self._enqueue_notification(
                    "AudioRouterNow — 诊断报告",
                    f"已保存：{path.name} — 无法打开邮件。"
                    f"请将文件发送至 {diagnostic.DEVELOPER_EMAIL}",
                )

        threading.Thread(target=_run, name="diagnostic-report", daemon=True).start()

    def _uninstall(self, sender):
        # Reentrancy-Guard: NSPopover bleibt nach Klick offen → Doppelklick möglich.
        if getattr(self, "_uninstalling", False):
            return
        self._uninstalling = True
        if not first_launch._show_uninstall_confirm():
            self._uninstalling = False
            return
        # Main-Thread NICHT blockieren: UI sofort in "Uninstalling"-Zustand,
        # eigentliche Arbeit (sleep, osascript-Admin, killall) im Background.
        self._ui_timer.stop()
        # NSPopover-Migration: Popover sauber schliessen (falls aktiv).
        if getattr(self, "_status_popover", None) is not None:
            self._status_popover.teardown()
        # P1: Volume-Listener abmelden (event-driven, kein Poll-Thread mehr)
        try:
            unregister_volume_listener()
        except Exception:
            pass
        # Tranche A: Health-Poll-Thread sauber beenden
        if hasattr(self, '_health_poll_stop'):
            self._health_poll_stop.set()
        try:
            self._helper.shutdown()
        except Exception:
            pass

        # Sichtbares Feedback ohne Blockieren.
        try:
            self.title = "正在卸载…"
        except Exception:
            pass

        # Ergebnis-Slot (GIL-atomare Zuweisung aus dem Worker reicht).
        self._uninstall_result = None

        def _worker():
            try:
                result = first_launch.uninstall_all()  # blockiert NUR diesen Thread
            except Exception as exc:  # defensiv — Thread darf nie still sterben
                result = (False, f"卸载过程中发生意外错误：\n{exc}")
            self._uninstall_result = result

        threading.Thread(
            target=_worker, name="arn-uninstall", daemon=True
        ).start()

        # Ergebnis im Main-Thread abholen (one-shot Poll-Timer, starke Ref).
        self._uninstall_result_timer = rumps.Timer(self._uninstall_poll_result, 0.3)
        self._uninstall_result_timer.start()

    def _uninstall_poll_result(self, timer):
        """Main-Thread-Callback: holt Ergebnis aus dem Uninstall-Worker-Thread."""
        result = self._uninstall_result
        if result is None:
            return  # Worker noch nicht fertig — weiter pollen
        timer.stop()
        success, msg = result
        if success:
            rumps.alert(
                title="AudioRouterNow 已卸载",
                message="所有组件已移除。\n\n"
                        "请将 AudioRouterNow.app 拖入废纸篓以完成卸载。",
                ok="完成",
            )
            rumps.quit_application()
            # Gürtel-und-Hosenträger: garantierter Exit, falls terminate_
            # ausnahmsweise nicht durchgreift (Cleanup ist bereits erfolgt).
            def _hard_exit():
                time.sleep(3.0)
                os._exit(0)
            threading.Thread(target=_hard_exit, name="arn-hardexit", daemon=True).start()
        else:
            # Abbruch/Fehler: UI zurück in Normalzustand.
            self._uninstalling = False  # Reentrancy-Guard freigeben
            try:
                self.title = None  # rumps: None → nur Icon (Default-Zustand)
            except Exception:
                pass
            rumps.alert(title="卸载未完成", message=msg, ok="确定")
            self._ui_timer.start()

    def _quit_app(self, sender):
        self._ui_timer.stop()
        # NSPopover-Migration: Popover sauber schliessen (falls aktiv).
        if getattr(self, "_status_popover", None) is not None:
            self._status_popover.teardown()
        # P1: Volume-Listener abmelden (event-driven, kein Poll-Thread mehr)
        try:
            unregister_volume_listener()
        except Exception:
            pass
        # Tranche A: Health-Poll-Thread sauber beenden
        if hasattr(self, '_health_poll_stop'):
            self._health_poll_stop.set()
        self._device_manager.stop()
        # Helper sauber beenden — verhindert Orphan-Prozesse.
        # Der Helper stoppt seinen Keep-Alive IOProc im Cleanup selbst.
        self._helper.shutdown()
        save_config(self._config)
        rumps.quit_application()

    # ------------------------------------------------------------------
    # Background-callbacks
    # ------------------------------------------------------------------

    def _on_devices_changed(self, new_devices: list):
        self._device_update_pending = True

    def _enqueue_notification(self, title: str, message: str) -> None:
        """K2: Thread-safe — Notification für den Main-Thread einreihen.
        Background-Threads dürfen rumps.notification nicht direkt aufrufen;
        der UI-Timer (_process_pending_updates) konsumiert die Queue."""
        with self._pending_notifications_lock:
            self._pending_notifications.append((title, message))

    def _process_pending_updates(self, timer):
        # K2: Pending notifications vom Main-Thread senden
        with self._pending_notifications_lock:
            pending = self._pending_notifications[:]
            self._pending_notifications.clear()
        for title, message in pending:
            rumps.notification(title, "", message)

        # K2: Pending reconnect autostart (vom spin-reconnect-Thread gesetzt)
        if self._needs_reconnect_autostart:
            self._needs_reconnect_autostart = False
            self._auto_start_if_configured()

        # P3: coreaudiod-Watchdog-Trip-Dialog (muss auf Main-Thread laufen).
        if self._coreaudiod_spin_detected:
            self._coreaudiod_spin_detected = False
            self._show_coreaudiod_spin_dialog()

        # Device-Liste aktualisieren
        if self._device_update_pending:
            self._device_update_pending = False
            # H5: Unavailable-Set bei Hot-Plug neu berechnen. Geraete, die wieder
            # auftauchen, wandern zurueck nach _active_device_names; verschwundene
            # aktive Geraete werden zu unavailable. Beide Sets bleiben disjunkt.
            scanned = {d.name for d in self._device_manager.get_output_devices()}
            intended = self._active_device_names | self._unavailable_devices
            self._unavailable_devices = intended - scanned
            self._active_device_names = self._active_device_names & scanned
            self._refresh_view()

        # F8: Status-Update via Status-Cache statt blockierendem Socket-Ping
        # auf dem Main-Thread — der health-poll-Loop (200ms) befuellt den Cache.
        alive_now = self._cached_status(max_age=1.5) is not None
        if alive_now != self._helper_alive:
            old_alive = self._helper_alive
            self._helper_alive = alive_now
            # _update_status_ui() wird unten bei jedem Tick aufgerufen.
            # Helper went from dead → alive (e.g., slow start, or respawn succeeded)
            if alive_now and not old_alive:
                logger.info("Helper jetzt erreichbar — Outputs neu konfigurieren")
                # H4: Healer-Zustand + Trip-Notifications zuruecksetzen — der
                # neue Helper-Prozess kennt die alten Breaker-Trips nicht.
                self._healer.reset_all()
                self._notified_trips.clear()
                self._auto_start_if_configured()
            # Helper went from alive → dead → try to respawn
            elif not alive_now and old_alive:
                logger.warning("Helper nicht mehr erreichbar — versuche Neustart")
                def _respawn():
                    ok = self._helper.ensure_running()
                    if ok:
                        logger.info("Helper erfolgreich neugestartet")
                    else:
                        logger.error("Helper-Neustart fehlgeschlagen")
                threading.Thread(target=_respawn, name="helper-respawn", daemon=True).start()

        # Status-Zeile bei JEDEM Tick aktualisieren — nicht nur bei Helper-
        # Zustandswechsel. Noetig damit z.B. externes Umstellen des System-
        # Audio-Outputs (routed_here) zeitnah erkannt wird. Caching in
        # _update_status_ui verhindert unnoetiges Neu-Rendern.
        self._update_status_ui()

        # Fix-3: Leichtgewichtiger Retry — nur _apply_active_outputs(),
        # KEIN disruptives _auto_start_if_configured() (das würde Default-Output
        # wiederholt neu setzen und laufende Streams unterbrechen).
        if self._needs_reconfigure and alive_now:
            if self._reconfigure_attempts < 5:
                # P8: Cache lesen statt eigenem Socket-Connect. Faellt der Cache
                # leer aus (z.B. Helper gerade erst hochgefahren), gilt das als
                # "noch nicht ready" — der naechste Timer-Tick versucht es erneut.
                status = self._cached_status()
                if status is not None and status.get('ready') is not False:
                    self._reconfigure_attempts += 1
                    logger.info(
                        "Helper SHM bereit — Outputs neu konfigurieren (Retry %d/5)",
                        self._reconfigure_attempts,
                    )
                    if self._apply_active_outputs():
                        self._needs_reconfigure = False
                        self._reconfigure_attempts = 0
            else:
                logger.warning(
                    "Outputs-Retry erschöpft (5/5) — Helper antwortet nicht mit ready"
                )
                self._needs_reconfigure = False
                self._reconfigure_attempts = 0

        # Donation-Hint einmalig nach Verzögerung
        hint_at = self._donation_hint_at
        if hint_at is not None and time.monotonic() >= hint_at:
            self._donation_hint_at = None
            rumps.notification(
                title="AudioRouterNow 正在工作",
                subtitle="",
                message=(
                    "你好，我是 Mauricio — 这是我独立开发的应用。"
                    "它永久免费。"
                    "如果它节省了你的时间，欢迎通过菜单支持。",
                ),
            )

        # P1: Volume-Sync ist jetzt event-driven (CoreAudio Property-Listener,
        # siehe _on_volume_changed). Kein Poll-Thread, kein osascript mehr.

    def _on_volume_changed(self):
        """P1: CoreAudio-Listener-Callback bei Lautstaerke-Aenderung des
        Standard-Ausgabegeraets. Laeuft auf einem CoreAudio-Thread.

        Wenn das Standard-Ausgabegeraet Audio Router ist, hat die Aenderung den
        Driver bereits via SetPropertyData → gVolume → volume_q16 erreicht; es
        ist nichts weiter zu tun. Der Callback dient als Ersatz fuer den
        frueheren osascript-Poll und kann hier fuer UI-Reaktionen genutzt
        werden. Bewusst schlank gehalten (kein Subprozess, kein Blockieren)."""
        try:
            logger.debug("Volume-Aenderung erkannt (event-driven)")
        except Exception:
            pass

    def _health_poll_loop(self):
        """Tranche A: Daemon-Thread für Health-Telemetrie (200ms Intervall).
        Rein observierend — kein Eingriff in den Audio-Pfad."""
        while not self._health_poll_stop.wait(0.2):
            # M5: Startup-Grace — erste Iterationen kein "critical" melden
            # (Helper/SHM sind beim App-Start noch nicht zwingend bereit).
            grace = self._initial_health_grace > 0
            if grace:
                self._initial_health_grace -= 1

            # P3/K1: coreaudiod-Watchdog-Trip ZUERST erkennen — Flag-Datei
            # prüfen, VOR get_status (der Helper kann bei Spin haengen).
            # Nur lesen wenn noch kein Trip gemeldet (Dialog läuft gerade).
            if not self._coreaudiod_spin_detected and _SPIN_FLAG_PATH.exists():
                try:
                    _SPIN_FLAG_PATH.unlink()   # sofort löschen — kein Doppel-Dialog
                except OSError:
                    pass
                self._coreaudiod_spin_detected = True   # Main-Thread zeigt Dialog

            # K1: get_status IMMER aufrufen — kein _helper_alive-Guard davor.
            # Der alte Guard verhinderte, dass der Cache je befuellt wurde,
            # wenn alive=False war (Deadlock: alive haengt am Cache, F8).
            try:
                status = self._helper.get_status(timeout=0.15)
            except Exception as e:
                logger.debug("health_poll_loop get_status Fehler: %s", e)
                status = None

            if status is None:
                # P8: Cache invalidieren — Helper antwortet nicht.
                self._status_cache = None
                self._health_level = "degraded" if grace else "critical"
                continue

            # P8: Frischen Status zentral cachen fuer _compute_status /
            # _process_pending_updates (vermeidet zusaetzliche Socket-Connects).
            self._status_cache = status
            self._status_cache_ts = time.monotonic()

            # H-8: is_audio_router_default() hier im Background-Thread cachen —
            # CoreAudio-Syscall nie auf dem 0.5s-UI-Timer-Tick.
            try:
                self._router_is_default = is_audio_router_default()
            except Exception:
                pass

            # K1: Exception-Guard um health_monitor.update()
            sh = None
            try:
                audio_flowing = int(status.get("ring_frames", 0)) > 0
                sh = self._health_monitor.update(status, audio_flowing)
                level = sh.level
                if grace and level == "critical":
                    level = "degraded"   # M5: Startup-Grace
                self._health_level = level   # GIL-atomare Zuweisung
            except Exception as e:
                logger.debug("health_poll_loop health_monitor Fehler: %s", e)

            if sh is None:
                continue

            # Tranche B: Heilung anstoßen — K1: eigener Exception-Guard
            try:
                prev_tripped = set(self._healer.tripped_outputs())
                self._healer.process(sh)
                # Tripped-Outputs → Notification (einmalig pro Trip-Ereignis)
                # N3: _notified_trips wird in __init__ initialisiert.
                # Breaker, die sich erholt haben: aus dem Notified-Set entfernen
                current_tripped = set(self._healer.tripped_outputs())
                recovered = prev_tripped - current_tripped
                self._notified_trips -= recovered
                # Neue Trips notifizieren
                new_trips = current_tripped - self._notified_trips
                for (uid, ch_off) in new_trips:
                    # M6: Im Breaker gespeicherten Device-Namen nutzen — der
                    # Output kann zum Trip-Zeitpunkt bereits aus sh.outputs
                    # verschwunden sein.
                    dev_name = self._healer.breaker_name(uid, ch_off) or uid
                    self._notified_trips.add((uid, ch_off))
                    # K2: kein rumps.notification aus Background-Thread — enqueuen
                    self._enqueue_notification(
                        "AudioRouterNow — 输出不可达",
                        f"'{dev_name}' Ch{ch_off+1}-{ch_off+2} 无法恢复。"
                        "请重新连接设备或通过菜单重启。",
                    )
            except Exception as e:
                logger.debug("health_poll_loop healer Fehler: %s", e)

    def _cached_status(self, max_age: float = 1.0) -> dict | None:
        """P8: Liefert den vom health-poll-Loop befuellten Status-Cache, sofern
        nicht aelter als max_age Sekunden. Vermeidet eigene Socket-Connects in
        haeufig aufgerufenen Pfaden (UI-Timer, Status-Berechnung)."""
        cache = self._status_cache
        if cache is None:
            return None
        if (time.monotonic() - self._status_cache_ts) > max_age:
            return None
        return cache

    def _compute_status(self) -> tuple[str, object]:
        """
        Berechnet den aktuellen Systemzustand und liefert (title, action_key).

        action_key ist ein String, der _status_action zur Dispatch-Entscheidung
        dient ("restart_helper" / "switch_audio"), oder None wenn die Zeile
        nicht klickbar ist.

        H2: Der angezeigte Routing-Zustand wird aus dem REALEN Helper-Status
        (status['active']) abgeleitet, NICHT aus der gespeicherten Auswahl
        (_active_device_names). status['active'] ist die Autoritaet darueber,
        welche Outputs der Helper tatsaechlich bedient — die gespeicherte
        Auswahl kann davon abweichen (Device weg, Fan-out fehlgeschlagen).

        Zustands-Matrix (in Prioritaet):
          0. driver_abi_ok        → 🔴 Driver update required
          1. helper_alive         → ⚠️  Helper not responding
          2. outputs_selected     → 🔴 No output selected
          3. routed_here          → 🔴 Audio Router not system default
          4. selected & n_active==0 → 🔴 Routing failed — no output (CASE-001)
          5. ring_frames          → audio_flowing
          6. n_active == m_total & !audio_flowing → 🟡 Ready
          7. 0 < n_active < m_total → 🟢 Routing active N/M (>=1 Geraet aktiv → gruen)
          8. voll aktiv & audio_flowing → 🟢 Routing active (Health-Ampel)
        """
        helper_alive = self._helper_alive
        outputs_selected = bool(self._active_device_names)

        # 0. P10: Treiber-ABI inkompatibel → alles andere zweitrangig.
        if not getattr(self, "_driver_abi_ok", True):
            return ("🔴  需要更新驱动 — 点击重新安装", "reinstall_driver")

        # 1. Helper tot → alles andere irrelevant
        if not helper_alive:
            return ("⚠️  助手无响应 — 点击重启", "restart_helper")

        # 2. Helper lebt, aber kein Output gewaehlt
        if not outputs_selected:
            return ("🔴  未选择输出设备 — 请在下方选择", None)

        # 3. routed_here pruefen — H-8: Cache aus health-poll-Thread, kein
        #    synchroner CoreAudio-Call auf dem Main-Thread (0.5s-UI-Tick).
        #    H2: Icon 🔴 (nicht 🟡) — ist der Treiber NICHT System-Default,
        #    fliesst ueberhaupt kein Audio durch den Router. Harter Fehler.
        routed_here = self._router_is_default
        if not routed_here:
            return ("🔴  Audio Router 不是系统默认输出 — 点击修复", "switch_audio")

        # H2: REALEN Routing-Zustand aus dem Helper-Status ableiten, NICHT aus
        #     der gespeicherten Auswahl. status['active'] ist die Autoritaet
        #     darueber, welche Outputs der Helper tatsaechlich bedient.
        #     P8: aus dem zentralen Status-Cache (health-poll-Loop, 200ms).
        #     max_age=1.5 muss mit dem helper_alive-Check (_helper_alive, oben aus
        #     _cached_status(max_age=1.5)) uebereinstimmen — sonst zeigt das
        #     1.0-1.5s-Fenster faelschlich "Routing failed".
        status = self._cached_status(max_age=1.5)
        active_entries = status.get("active", []) if isinstance(status, dict) else []
        active_names = sorted({
            str(e["name"]) for e in active_entries
            if isinstance(e, dict) and e.get("name")
        })
        n_active = len(active_names)
        selected = self._active_device_names
        unavailable = getattr(self, "_unavailable_devices", set())
        # m_total = erwartete Geraete = gewaehlt + (stale/unavailable). Past
        # Schritt 2 ist selected nicht leer → m_total >= 1 (kein /0 moeglich).
        m_total = len(selected) + len(unavailable)

        # 4. CASE-001: Default ist korrekt gesetzt, eine Auswahl existiert, aber
        #    der Helper bedient KEIN Geraet → Audio versickert im Treiber.
        #    Harter Fehlerzustand.
        #    Edge-Case Pre-Roll: direkt nach set_outputs kann active[] fuer einen
        #    Tick leer sein (Start-Transient). Der _reconcile_drift_count-
        #    Mechanismus federt nur die Auswahl-Korrektur ab, nicht den Status-
        #    Pfad — bekannte Limitierung: ein einzelner 0.5s-Tick kann hier
        #    "Routing failed" zeigen, der naechste Tick korrigiert sobald
        #    active[] befuellt ist.
        if selected and n_active == 0:
            return ("🔴  路由失败 — 无输出", None)

        # 5. audio_flowing aus ring_frames ableiten.
        ring_frames = status.get("ring_frames", 0) if isinstance(status, dict) else 0
        try:
            audio_flowing = int(ring_frames) > 0
        except (TypeError, ValueError):
            audio_flowing = False

        # 6. Ready-State — alle erwarteten Outputs aktiv, aber noch kein Audio.
        #    Sanfter Uebergangszustand beim Start; verhindert falsches Gruen.
        if m_total > 0 and n_active == m_total and not audio_flowing:
            return ("🟡  就绪 — 播放音频以开始路由", None)

        # 7. Teilweises Routing — nur ein Teil der erwarteten Geraete ist aktiv
        #    (z.B. ein Output verschwunden / Fan-out teilweise fehlgeschlagen).
        #    UX-Fix (2026-06-29): Solange MINDESTENS EIN Geraet aktiv ist
        #    (0 < n_active), fliesst Audio weiter — das Icon bleibt GRUEN.
        #    Ein getrenntes Geraet (USB-Soundkarte etc.) ist KEIN Fehler, wenn
        #    andere Outputs noch bedient werden. Frueher: 🟡 orange, was
        #    faelschlich "Audio kaputt" suggerierte. Der Statustext zeigt die
        #    "(N unavailable)"-Transparenz weiterhin an — nur das Icon ist gruen.
        #    Orange/Rot bleibt den echten Fehlerzustaenden vorbehalten:
        #    n_active == 0 wird oben in Schritt 4 als 🔴 abgefangen.
        if 0 < n_active < m_total:
            missing_from_active = (set(selected) | unavailable) - set(active_names)
            n_missing = len(missing_from_active)
            return (
                f"🟢  路由活跃 — {n_active}/{m_total} 个设备"
                f"（{n_missing} 个不可用）",
                None,
            )

        # 8. Voll aktiv und Audio fliesst → gruen. Device-Namen aus active_names
        #    (dem REALEN Helper-Zustand), NICHT aus _active_device_names.
        if n_active > 2:
            names_str = f"{n_active} 个设备"
        else:
            names_str = ", ".join(active_names)

        # Tranche A: Health-Ampel in den Routing-Status integrieren — NACH dem
        #    audio_flowing-Gate eingehaengt.
        health_level = getattr(self, '_health_level', 'healthy')
        if health_level == "critical":
            icon_override = "🔴"
        elif health_level == "degraded":
            icon_override = "🟡"
        else:
            icon_override = "🟢"

        # Tooltip mit Health-Reason (falls vorhanden)
        sh = getattr(self._health_monitor, 'health', None) if hasattr(self, '_health_monitor') else None
        reason_suffix = ""
        if sh and sh.reasons and health_level != "healthy":
            reason_suffix = f" — {sh.reasons[0]}"

        return (f"{icon_override}  Routing active — {names_str}{reason_suffix}", None)

    def _status_action(self, sender):
        """
        Dispatcher fuer Klicks auf die Status-Zeile. Fuehrt die zum aktuell
        gecachten Zustand passende Aktion aus.
        """
        _, action_key = self._last_status_cache
        if action_key == "restart_helper":
            self._restart_helper(sender)
        elif action_key == "switch_audio":
            self._switch_system_audio(sender)
        elif action_key == "reinstall_driver":
            self._reinstall_driver(sender)

    def _reinstall_driver(self, sender):
        """P10: Treiber bei ABI-Mismatch neu installieren (Klick auf Status-Zeile)."""
        try:
            success, error_msg = first_launch.install_driver()
            if success and first_launch.driver_abi_matches():
                self._driver_abi_ok = True
                rumps.alert(
                    title="AudioRouterNow",
                    message="驱动已更新。请重启 AudioRouterNow 以完成更新。",
                    ok="确定",
                )
            else:
                rumps.alert(
                    title="AudioRouterNow — 驱动更新失败",
                    message=(error_msg or "驱动 ABI 版本仍然不匹配。")
                            + "\n\n请重新安装 AudioRouterNow。",
                    ok="确定",
                )
        except Exception as e:
            logger.error("Driver-Reinstall fehlgeschlagen: %s", e)

    def _restart_helper(self, sender):
        """
        Startet den Helper neu (analog zur _respawn-Logik in
        _process_pending_updates) in einem Thread, damit die UI nicht blockiert.
        """
        def _restart():
            ok = self._helper.ensure_running()
            if ok:
                logger.info("Helper erfolgreich neugestartet (manuell via Status-Zeile)")
            else:
                logger.error("Manueller Helper-Neustart fehlgeschlagen")
        threading.Thread(target=_restart, name="helper-manual-restart", daemon=True).start()

    def _show_coreaudiod_spin_dialog(self):
        """P3: Zeigt Recovery-Dialog nach erkanntem coreaudiod CPU-Spin.

        Der Watchdog im Helper hat coreaudiod bei >90% CPU über >5s erkannt,
        alle eigenen IOProcs gestoppt und die Flag-Datei geschrieben.
        Wir bieten dem Nutzer einen kontrollierten Neustart des Audio-Systems an.
        """
        import subprocess
        response = rumps.alert(
            title="AudioRouterNow — 音频系统卡死",
            message=(
                "检测到音频系统（coreaudiod）CPU 占用过高。\n\n"
                "AudioRouterNow 已停止音频输出以防止系统冻结。\n\n"
                "是否重启音频系统以恢复正常？"
            ),
            ok="重启音频系统",
            cancel="忽略",
        )
        if response == 1:
            try:
                result = subprocess.run(
                    [
                        "osascript", "-e",
                        'do shell script "launchctl kickstart -k system/com.apple.audio.coreaudiod"'
                        ' with administrator privileges',
                    ],
                    capture_output=True,
                    timeout=30,
                )
                if result.returncode == 0:
                    logger.info("coreaudiod erfolgreich neu gestartet via osascript")
                    rumps.notification(
                        title="AudioRouterNow",
                        subtitle="",
                        message="音频系统已重启。正在重新连接输出…",
                    )
                    # Outputs nach kurzer Pause neu verbinden.
                    # K2: kein _auto_start_if_configured() aus Background-Thread —
                    # Flag setzen, der UI-Timer ruft es auf dem Main-Thread auf.
                    def _reconnect():
                        import time as _time
                        _time.sleep(3.0)
                        self._needs_reconnect_autostart = True
                    threading.Thread(target=_reconnect, name="spin-reconnect", daemon=True).start()
                else:
                    err = result.stderr.decode(errors="replace").strip()
                    logger.warning("coreaudiod-Neustart fehlgeschlagen: %s", err)
                    rumps.alert(
                        title="AudioRouterNow — 重启失败",
                        message="无法重启音频系统。\n\n"
                                "如果问题持续，请重启 Mac。",
                        ok="确定",
                    )
            except Exception as e:
                logger.error("coreaudiod-Neustart Exception: %s", e)

    def _handle_media_key(self, event):
        """
        Interceptiert macOS Media Keys (Volume Up/Down/Mute).

        Keyboard-Volume-Keys senden NSSystemDefined-Events mit subtype 8.
        Sie erreichen virtuelle HAL-Devices nicht direkt — dieser Handler
        verarbeitet sie manuell: liest den aktuellen Output-Volume, passt
        ihn an und setzt ihn direkt via CoreAudio (P1 — was den Driver's
        SetPropertyData korrekt triggert und volume_q16 im SHM aktualisiert).

        Key-Codes (NX_KEYTYPE_*): 2=Volume Down, 3=Volume Up, 7=Mute.
        data1-Format: bits 31-16 = key code, bits 15-8 = key state (0xA=down).
        """
        try:
            if event.type() != 14:   # NSSystemDefined
                return
            if event.subtype() != 8:  # Media key subtype
                return
            data = event.data1()
            key_code  = (data & 0xFFFF0000) >> 16
            key_state = (data & 0x0000FF00) >> 8
            if key_state != 0xA:      # Nur Key-Down verarbeiten
                return

            # M4: Key-Code in die Volume-Queue legen — der Event-Handler kehrt
            # sofort zurueck, der Worker-Thread serialisiert die Aenderungen
            # (kein Thread pro Tastendruck mehr → keine Read/Write-Races bei
            # schnellen Key-Repeats).
            self._volume_queue.put(key_code)
        except Exception as exc:
            logger.debug(f"_handle_media_key Fehler: {exc}")

    def _volume_worker_loop(self):
        """M4: Worker-Thread — verarbeitet Media-Key-Volume-Aenderungen
        seriell aus der Queue. None als Sentinel beendet den Loop."""
        while True:
            key_code = self._volume_queue.get()
            if key_code is None:
                break
            try:
                self._apply_media_key_volume(key_code)
            except Exception as exc:
                logger.debug("Volume-Worker Fehler: %s", exc)

    @staticmethod
    def _apply_media_key_volume(kc: int) -> None:
        """P1/M4: Volume direkt via CoreAudio setzen (kein osascript-Subprozess)."""
        try:
            current = get_default_output_volume()  # 0.0–1.0
        except Exception:
            return

        STEP = 1.0 / 15.0  # ~15 Stufen wie macOS-Standard
        if kc == 3:    # Volume Up (NX_KEYTYPE_SOUND_UP)
            new_vol = min(1.0, current + STEP)
            set_default_output_volume(new_vol)
        elif kc == 2:  # Volume Down (NX_KEYTYPE_SOUND_DOWN)
            new_vol = max(0.0, current - STEP)
            set_default_output_volume(new_vol)
        elif kc == 7:  # Mute (NX_KEYTYPE_MUTE) — toggeln
            # H1: Echten Mute-Zustand lesen statt aus der Lautstaerke zu raten —
            # bei Volume>0 UND gemutetem Device toggelte der alte Code falsch.
            muted_now = get_default_output_muted()
            set_muted(not muted_now)
            new_vol = current if muted_now else 0.0
        else:
            return
        logger.debug("Media Key: volume %.0f%% → %.0f%%",
                     current * 100.0, new_vol * 100.0)

    def _update_status_ui(self):
        title, action_key = self._compute_status()

        # Menueleisten-Icon spiegelt den Zustand (erstes Zeichen des Titles).
        icon = title[:1]

        # Flacker-Schutz: nur neu setzen wenn sich (title, action_key) aendert.
        if (title, action_key) == self._last_status_cache:
            return
        self._last_status_cache = (title, action_key)

        self.title = icon
        self._status_item.title = title
        if action_key is None:
            self._status_item.set_callback(None)
        else:
            self._status_item.set_callback(self._status_action)

        # WARNING-2-Fix: Im Popover-Modus die offene Ansicht live nachziehen,
        # damit Status-Wechsel (Helper stirbt/erwacht, Driver-ABI etc.) sofort
        # sichtbar sind statt erst beim naechsten Device-Hotplug. refresh() ist
        # no-op bei geschlossenem Popover und Main-Thread-geguarded. Bewusst
        # NICHT _refresh_view() — das wuerde im NSMenu-Modus _build_menu() bei
        # jedem Status-Tick neu bauen (Flicker/Overhead). Hier nur popover-scoped.
        if self._use_popover and self._status_popover is not None:
            self._status_popover.refresh()

    # ------------------------------------------------------------------
    # Helper-Integration
    # ------------------------------------------------------------------

    def _apply_active_outputs(self) -> bool:
        """
        Sendet die aktuelle Output-Konfiguration an den Helper.
        Gibt True bei Erfolg zurück, False wenn Helper noch nicht bereit (not_ready).
        """
        devices = self._device_manager.get_output_devices()
        # Name → UID Lookup
        name_to_uid = {d.name: d.uid for d in devices}

        specs: List[OutputSpec] = []
        for dev_name in self._active_device_names:
            uid = name_to_uid.get(dev_name)
            if not uid:
                logger.info(f"Device '{dev_name}' nicht im aktuellen Scan — ueberspringe")
                continue

            dev = next((d for d in devices if d.uid == uid), None)
            if dev is None:
                continue

            if dev.max_output_channels <= 2:
                specs.append(OutputSpec(uid=uid, ch_offset=0))
            else:
                offsets = self._device_offsets.get(dev_name, [0])
                for off in offsets:
                    specs.append(OutputSpec(uid=uid, ch_offset=off))

        resp = self._helper.set_outputs(specs)
        if resp is not None and resp.get('error') == 'not_ready':
            # Helper socket is up but SHM not yet ready — schedule retry via timer
            logger.info("Helper SHM noch nicht bereit — warte auf Bereitschaft (auto-retry)")
            self._needs_reconfigure = True
            return False
        self._needs_reconfigure = False

        # Multi-BT-Speaker: Apply saved per-device config (delay, channel, crossover)
        for spec in specs:
            cfg = self._device_config.get(spec.uid)
            if cfg.delay_ms > 0:
                self._helper.set_delay(spec.uid, cfg.delay_ms)
            if cfg.channel_route != "stereo":
                self._helper.set_channel_route(spec.uid, cfg.channel_route)
            if cfg.crossover != "full":
                self._helper.set_crossover(spec.uid, cfg.crossover, cfg.crossover_freq_hz)

        # Multi-BT-Speaker: Re-apply the multichannel channel mapping — the
        # helper zeroes mc_channel on fresh outputs, so without this the
        # mapping is lost on every reconfigure/helper restart.
        mc_config = self._device_config.get_multichannel()
        if mc_config.enabled:
            for m_uid, m_ch in build_multichannel_apply_plan(
                    mc_config, [s.uid for s in specs]):
                self._helper.set_multichannel(m_uid, m_ch)

        # W2-2: ADD erkennen — wenn neue Output-Keys hinzukamen, Healer-Karenz
        # starten (coreaudiod-Transport-Restart bei Multi-Output abfangen).
        new_keys = {(s.uid, s.ch_offset) for s in specs}
        added_keys = new_keys - self._applied_output_keys
        self._applied_output_keys = new_keys
        if added_keys and hasattr(self, "_healer"):
            self._healer.notify_output_added()

        if resp is None:
            logger.warning("Helper antwortet nicht — bitte prüfen")
        else:
            logger.info(f"Outputs an Helper gesendet ({len(specs)}): ok={resp.get('ok')}")
            # P2: Menue-Zustand mit den TATSAECHLICH aktiven Outputs des Helpers
            # abgleichen. Wenn z.B. ein Output nicht startbar war (Device weg,
            # SR-Mismatch), korrigieren wir die interne Auswahl, damit das Menue
            # nicht "aktiv" anzeigt was real nicht laeuft.
            self._reconcile_active_outputs(resp)

        # Donation-Hint Trigger bei erstem erfolgreichen Setup
        if specs and not self._config.donation_hint_shown:
            self._config.donation_hint_shown = True
            save_config(self._config)
            self._donation_hint_at = time.monotonic() + DONATION_HINT_DELAY

        return True

    def _reconcile_active_outputs(self, resp: dict) -> None:
        """P2: Gleicht die interne Auswahl (_active_device_names / _device_offsets)
        mit den TATSAECHLICH aktiven Outputs des Helpers (resp['active']) ab.

        Der Helper ist die Autoritaet darueber, was real laeuft: konnte ein
        gewuenschter Output nicht gestartet werden (Device verschwunden,
        IOProc-Fehler), taucht er nicht in 'active' auf. Bei Divergenz korrigieren
        wir die interne Auswahl, persistieren sie und bauen das Menue auf dem
        Main-Thread neu (via _device_update_pending, das der UI-Timer konsumiert).
        """
        active = resp.get('active')
        if not isinstance(active, list):
            return

        # Tatsaechlich aktive (uid, ch_offset)-Tupel + uid→name Mapping vom Helper.
        actual: set[tuple[str, int]] = set()
        uid_to_name: dict[str, str] = {}
        for entry in active:
            try:
                uid = str(entry['uid'])
                off = int(entry['ch_offset'])
            except (KeyError, TypeError, ValueError):
                continue
            actual.add((uid, off))
            name = entry.get('name')
            if name:
                uid_to_name[uid] = str(name)

        # Erwartete (uid, ch_offset)-Tupel aus dem internen Zustand bilden.
        devices = self._device_manager.get_output_devices()
        name_to_uid = {d.name: d.uid for d in devices}
        expected: set[tuple[str, int]] = set()
        for dev_name in self._active_device_names:
            uid = name_to_uid.get(dev_name)
            if not uid:
                continue
            for off in self._device_offsets.get(dev_name, [0]):
                expected.add((uid, int(off)))

        if actual == expected:
            self._reconcile_drift_count = 0   # H4: Uebereinstimmung — Zaehler reset
            return  # Kein Drift — nichts zu tun.

        # H4: Grace-Period — Drift muss 3 Mal in Folge bestehen, bevor wir
        # persistieren und die UI anpassen (transiente Zustaende direkt nach
        # set_outputs/Device-Reinit sollen die Config nicht zerstoeren).
        self._reconcile_drift_count += 1
        if self._reconcile_drift_count < 3:
            logger.debug("P2/H4: Output-Drift erkannt (%d/3) — warte auf Bestaetigung",
                         self._reconcile_drift_count)
            return
        self._reconcile_drift_count = 0

        logger.info("P2: Output-Drift erkannt — erwartet=%s, tatsaechlich=%s — korrigiere",
                    sorted(expected), sorted(actual))

        # Internen Zustand auf die tatsaechlich aktiven Outputs zurueckbauen.
        new_names: set[str] = set()
        new_offsets: Dict[str, List[int]] = {}
        # uid→name auch aus dem aktuellen Device-Scan ergaenzen (fuer Namen, die
        # der Helper nicht mitgeliefert hat).
        uid_to_name_scan = {d.uid: d.name for d in devices}
        for (uid, off) in actual:
            name = uid_to_name.get(uid) or uid_to_name_scan.get(uid)
            if not name:
                # Unbekanntes Device — koennen wir nicht im Menue darstellen, ueberspringen.
                continue
            new_names.add(name)
            new_offsets.setdefault(name, []).append(off)

        for n in new_offsets:
            new_offsets[n] = sorted(set(new_offsets[n]))

        # Keep unavailable set consistent after reconcile
        scanned = {d.name for d in devices}
        self._active_device_names = new_names & scanned
        intended = new_names | self._unavailable_devices
        self._unavailable_devices = intended - scanned
        self._device_offsets = new_offsets

        # Persistieren.
        self._config.output_device_names = list(self._active_device_names)
        self._config.output_device_offsets = {
            k: list(v) for k, v in self._device_offsets.items()
        }
        save_config(self._config)

        # Menue auf dem Main-Thread neu bauen (UI-Timer konsumiert das Flag).
        self._device_update_pending = True

    def _auto_start_if_configured(self):
        """
        Stellt beim App-Start sicher dass Audio Router aktiv läuft.

        Reihenfolge (Fix-4):
          1. Keep-Alive IOProc starten → gDeviceIsRunning=1 BEVOR Default-Switch
          2. Default-Output idempotent auf Audio Router setzen (nur wenn nötig)
          3. Beste Sample-Rate anwenden
          4. Helper-Outputs konfigurieren

        Durch Schritt 1 findet Apple Music/Spotify beim Default-Switch (Schritt 2)
        ein bereits laufendes Device vor und öffnet seinen Stream sofort.
        """
        if not self._active_device_names:
            logger.info("Auto-start: keine gespeicherten Devices")
            self._update_status_ui()
            return

        logger.info("Auto-start: lade Outputs %s", ", ".join(self._active_device_names))

        # Keep-Alive wird vom C-Helper verwaltet (ab v2.6) — kein Python-ctypes-Callback.
        # Default-Output idempotent setzen (nur wenn nötig).
        if not is_audio_router_default():
            # W2-1: physischen Default-Pegel VOR dem Switch lesen.
            prev_level = get_default_output_volume()
            set_default_output_device(AUDIO_ROUTER_DEVICE_NAME)
            set_default_system_output_device(AUDIO_ROUTER_DEVICE_NAME)
            self._propagate_hw_volume_on_switch(prev_level)
        else:
            logger.debug("Auto-start: Audio Router bereits Default — kein Switch nötig")

        self._apply_best_sample_rate()
        self._apply_active_outputs()
        self._update_status_ui()

    def _save_and_apply(self):
        had_outputs_before = bool(self._config.output_device_names)

        self._config.output_device_offsets = {
            k: list(v) for k, v in self._device_offsets.items()
        }
        self._config.output_device_names = list(self._active_device_names)
        save_config(self._config)

        # Auto-Switch: wenn der User das erste Output aktiviert,
        # System-Audio automatisch auf "Audio Router" umschalten.
        # Kein manueller Klick auf "System Audio → Audio Router" nötig.
        if self._active_device_names and not had_outputs_before:
            # W2-1: physischen Default-Pegel VOR dem Switch lesen.
            prev_level = get_default_output_volume()
            set_default_output_device(AUDIO_ROUTER_DEVICE_NAME)
            set_default_system_output_device(AUDIO_ROUTER_DEVICE_NAME)
            logger.info("Auto-Switch: System-Audio auf Audio Router umgestellt")

            # W2-1: zuvor hoerbaren Pegel auf physische Ziele propagieren.
            self._propagate_hw_volume_on_switch(prev_level)

            # Keep-Alive wird vom C-Helper verwaltet — kein Python-ctypes-Thread nötig.

        self._apply_active_outputs()
        if self._config.auto_sample_rate:
            self._apply_best_sample_rate()
        self._update_status_ui()

    def _restore_saved_outputs(self):
        if self._config.output_device_names:
            restored = self._device_manager.get_devices_by_names(
                self._config.output_device_names
            )
            restored_names = {d.name for d in restored}
            self._active_device_names = restored_names
            # H5: Diff zwischen Config und tatsaechlich gefundenen Geraeten —
            # nicht gefundene Outputs sind "unavailable" (Stale-Config).
            self._unavailable_devices = set(self._config.output_device_names) - restored_names
            self._device_offsets = {
                k: list(v) for k, v in self._config.output_device_offsets.items()
            }
            if restored:
                logger.info("Outputs aus Config wiederhergestellt: %s",
                            ", ".join(d.name for d in restored))
            if self._unavailable_devices:
                logger.info("Stale config — unavailable devices: %s",
                            ", ".join(sorted(self._unavailable_devices)))
        else:
            self._unavailable_devices = set()

        self._refresh_view()


def _ensure_secure_base_dir() -> None:
    """MC-5/P11: ~/.audiorouter MUSS mode=0700 haben — C-Helper prüft das."""
    _LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(_LOCK_DIR, 0o700)


def _acquire_instance_lock() -> None:
    global _lock_fd
    _ensure_secure_base_dir()
    try:
        # F9: Lock-File via os.open() + O_CREAT mit mode=0600 — kein "w"-Open,
        # das das Lock-File einer laufenden Instanz vor dem flock leeren würde.
        fd = os.open(str(_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
        _lock_fd = os.fdopen(fd, "r+")
        fcntl.flock(_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_fd.seek(0)
        _lock_fd.truncate()
        _lock_fd.write(str(os.getpid()))
        _lock_fd.flush()
    except IOError:
        rumps.alert(
            title="AudioRouterNow",
            message="AudioRouterNow 已在运行。请检查菜单栏图标。",
        )
        sys.exit(0)


def _setup_file_logging() -> None:
    _ensure_secure_base_dir()
    log_dir = Path.home() / ".audiorouter" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_dir / "audiorouter.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(name)-20s %(levelname)-8s %(message)s")
    )
    logging.getLogger().addHandler(file_handler)


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    _setup_file_logging()
    _acquire_instance_lock()

    from first_launch import check_and_install
    if not check_and_install():
        sys.exit(1)

    app = AudioRouterApp()
    app.run()


if __name__ == "__main__":
    main()
