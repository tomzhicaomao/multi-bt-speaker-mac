"""
onboarding.py — First-Run Wizard für AudioRouterNow.

Wird einmalig nach der ersten erfolgreichen Installation aufgerufen.
Erklärt dem User was installiert wurde und führt ihn durch die ersten Schritte.

Nutzt rumps.alert (blockierend, modal) — wird nach rumps-App-Init aufgerufen.
"""

import logging

logger = logging.getLogger(__name__)


def run_first_run_wizard(app, config) -> None:
    """
    Zeigt den dreistufigen First-Run-Wizard via blockierenden rumps.alert-Dialogen.

    Macht KEINE Annahmen über den App-State — nur rumps.alert + Config-Update.
    Muss nach rumps-App-Init aufgerufen werden (rumps.alert braucht einen
    laufenden App-Context).

    Args:
        app:    laufende rumps-App-Instanz (aktuell ungenutzt, für künftige Erweiterung).
        config: AppConfig-Instanz; bei Abschluss wird onboarding_done=True gesetzt.
    """
    try:
        import rumps
    except ImportError:
        # Test-Umgebung o.ä. ohne rumps — graceful skip.
        logger.debug("rumps nicht verfügbar — First-Run-Wizard übersprungen")
        return

    # Schritt 1 — Willkommen & Was wurde installiert
    rumps.alert(
        title="欢迎使用 AudioRouterNow 🎛️",
        message=(
            "AudioRouterNow 可将 Mac 的音频同时路由到多个输出设备。\n\n"
            "已安装内容：\n"
            "  • HAL 音频驱动 — 虚拟音频设备（无内核扩展）\n"
            "  • 辅助守护进程 — 后台运行，将音频路由到您的设备\n\n"
            "所有组件均本地运行，无需网络连接。\n"
            "没有任何数据离开您的 Mac。"
        ),
        ok="下一步 →",
    )

    # Schritt 2 — Outputs wählen
    rumps.alert(
        title="第 1 步，共 2 步 — 选择输出设备",
        message=(
            "点击菜单栏中的 🎛️ 图标，勾选您要使用的设备。\n\n"
            "您可以选择多个输出 — AudioRouterNow 会同时向所有设备播放。\n\n"
            "提示：您的选择会自动保存。"
        ),
        ok="下一步 →",
    )

    # Schritt 3 — You're set (erklärt den automatischen Switch)
    rumps.alert(
        title="第 2 步，共 2 步 — 准备就绪！",
        message=(
            "当您选择输出设备后，AudioRouterNow 会自动成为\n"
            "您的系统音频设备。\n\n"
            "播放任何音频 — 音乐、视频、系统声音 —\n"
            "都会路由到您选择的输出设备。\n\n"
            "菜单顶部的状态指示器会显示当前状态：\n"
            "  🟢 路由活跃\n"
            "  🟡 就绪（选择输出设备或检查系统音频）\n"
            "  🔴 未选择输出设备\n\n"
            "就是这样。尽情享受吧！🎧"
        ),
        ok="开始使用！",
    )

    config.onboarding_done = True
    logger.info("First-Run-Wizard abgeschlossen")
