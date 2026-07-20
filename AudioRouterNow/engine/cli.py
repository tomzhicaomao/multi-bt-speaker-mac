"""
CLI — Terminal-Interface fuer AudioRouterNow (Diagnose und Steuerung).

Audio laeuft ueber den nativen C-Helper-Daemon (AudioRouterNowHelper).
Python ist nur noch fuer UI und Konfiguration via Unix-Socket zustaendig.
sounddevice, SocketReceiver und RoutingEngine sind NICHT mehr Teil dieses CLIs.

Verwendung:
    python cli.py --list-devices
    python cli.py --status
    python cli.py --ping
    python cli.py --set-outputs AppleHDAEngineOutput:0 AppleUSBAudio:2
    python cli.py --start-helper
    python cli.py --stop-helper

Hinweis: --test-socket (v1) wurde durch --ping ersetzt.
"""

import argparse
import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger(__name__)


def cmd_list_devices():
    """Listet alle verfuegbaren CoreAudio Output-Devices mit UIDs auf."""
    try:
        from device_manager import DeviceManager
    except ImportError as e:
        print(f"错误：无法导入 device_manager：{e}")
        sys.exit(1)

    dm = DeviceManager()
    dm.start()
    devices = dm.get_output_devices()
    dm.stop()

    if not devices:
        print("未找到输出设备（需要 >= 2 声道）。")
        return

    print()
    print("可用 CoreAudio 输出设备：")
    print("-" * 72)
    print(f"  {'#':<4}  {'名称':<36}  {'声道':>4}  {'采样率':>8}  UID")
    print("-" * 72)

    for i, dev in enumerate(devices):
        sr_str = f"{dev.default_samplerate:.0f} Hz" if dev.default_samplerate else "未知"
        print(
            f"  {i:<4}  {dev.name:<36}  {dev.max_output_channels:>4}  "
            f"{sr_str:>8}  {dev.uid}"
        )

    print()
    print(f"找到 {len(devices)} 个设备。")
    print()
    print("提示：使用 --set-outputs <uid>:<ch_offset> 配置输出")
    print()


def cmd_status():
    """Fragt den Helper-Status via Config-Socket ab."""
    try:
        from helper_client import HelperClient
    except ImportError as e:
        print(f"错误：无法导入 helper_client：{e}")
        sys.exit(1)

    helper = HelperClient()
    status = helper.get_status()

    if status is None:
        print("错误：未收到助手状态。助手是否在运行？")
        print("  提示：python cli.py --ping")
        print("  提示：python cli.py --start-helper")
        sys.exit(1)

    print()
    print("助手状态：")
    print("-" * 40)
    for key, value in status.items():
        print(f"  {key}: {value}")
    print()


def cmd_ping():
    """Prueft ob der Helper-Daemon erreichbar ist."""
    try:
        from helper_client import HelperClient
    except ImportError as e:
        print(f"错误：无法导入 helper_client：{e}")
        sys.exit(1)

    helper = HelperClient()
    ok = helper.ping()

    if ok:
        print("助手可达（已收到 pong）。")
    else:
        print("错误：助手无响应。")
        print("  提示：python cli.py --start-helper")
        sys.exit(1)


def cmd_set_outputs(uid_offset_pairs: list):
    """
    Konfiguriert die Output-Streams des Helpers.

    Erwartet eine Liste von 'uid:ch_offset'-Strings.
    """
    try:
        from helper_client import HelperClient, OutputSpec
    except ImportError as e:
        print(f"错误：无法导入 helper_client：{e}")
        sys.exit(1)

    outputs = []
    for pair in uid_offset_pairs:
        parts = pair.rsplit(":", 1)
        if len(parts) != 2:
            print(f"错误：格式无效 '{pair}' — 期望 uid:ch_offset")
            sys.exit(1)
        uid, ch_offset_str = parts
        try:
            ch_offset = int(ch_offset_str)
        except ValueError:
            print(f"错误：ch_offset 必须为整数（'{pair}'）")
            sys.exit(1)
        outputs.append(OutputSpec(uid=uid, ch_offset=ch_offset))

    if not outputs:
        print("错误：未指定有效的 uid:ch_offset 对。")
        sys.exit(1)

    helper = HelperClient()
    print(f"设置 {len(outputs)} 个输出：")
    for o in outputs:
        print(f"  UID={o.uid}  ch_offset={o.ch_offset}")

    result = helper.set_outputs(outputs)

    if result is None:
        print("错误：助手无响应。")
        sys.exit(1)

    print()
    print("助手响应：")
    for key, value in result.items():
        print(f"  {key}: {value}")
    print()


def cmd_start_helper():
    """Startet den Helper-Daemon (falls noch nicht aktiv)."""
    try:
        from helper_client import HelperClient
    except ImportError as e:
        print(f"错误：无法导入 helper_client：{e}")
        sys.exit(1)

    helper = HelperClient()
    print("正在启动助手守护进程...")
    ok = helper.ensure_running()

    if ok:
        print("助手已运行。")
    else:
        print("错误：无法启动助手。")
        print("  日志：/tmp/audiorouter.helper.log")
        print("  错误：/tmp/audiorouter.helper.err")
        sys.exit(1)


def cmd_stop_helper():
    """Sendet Shutdown-Kommando an den Helper-Daemon."""
    try:
        from helper_client import HelperClient
    except ImportError as e:
        print(f"错误：无法导入 helper_client：{e}")
        sys.exit(1)

    helper = HelperClient()
    print("正在发送关闭命令...")
    helper.shutdown()
    print("关闭命令已发送。")
    print("注意：如果 launchd 管理助手，可能会自动重启。")


def main():
    parser = argparse.ArgumentParser(
        description="AudioRouterNow CLI — 诊断和控制",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  python cli.py --list-devices
  python cli.py --ping
  python cli.py --status
  python cli.py --set-outputs AppleHDAEngineOutput:0 AppleUSBAudio:2
  python cli.py --start-helper
  python cli.py --stop-helper

注意：--test-socket (v1) 已被 --ping 替代。
         --output / RoutingEngine / sounddevice 在 v2.0 中已移除。
        """,
    )

    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="显示所有可用的 CoreAudio 输出设备及 UID",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="通过 Config-Socket 查询助手状态",
    )
    parser.add_argument(
        "--ping",
        action="store_true",
        help="检查助手守护进程是否可达（替代 --test-socket）",
    )
    parser.add_argument(
        "--set-outputs",
        nargs="+",
        metavar="UID:CH_OFFSET",
        help="配置输出流（uid:ch_offset，一个或多个）",
    )
    parser.add_argument(
        "--start-helper",
        action="store_true",
        help="启动助手守护进程（如果未运行）",
    )
    parser.add_argument(
        "--stop-helper",
        action="store_true",
        help="向助手发送关闭命令",
    )

    # Verstecktes v1-Argument fuer Rueckwaerts-Hinweis
    parser.add_argument(
        "--test-socket",
        action="store_true",
        help=argparse.SUPPRESS,  # v1-Deprecation, nicht in Hilfe anzeigen
    )
    parser.add_argument(
        "--output",
        action="append",
        metavar="DEVICE_NAME",
        dest="outputs_v1",
        help=argparse.SUPPRESS,  # v1-Deprecation, nicht in Hilfe anzeigen
    )

    args = parser.parse_args()

    # v1-Deprecation-Hinweise
    if args.test_socket:
        print("注意：--test-socket 在 v2.0 中已不可用。")
        print("         请使用：python cli.py --ping")
        print()
        cmd_ping()
        return

    if args.outputs_v1:
        print("注意：--output / RoutingEngine 在 v2.0 中已移除。")
        print("         助手守护进程负责音频路由。")
        print("         使用 --set-outputs <uid>:<ch_offset> 进行配置。")
        print("         查看设备：python cli.py --list-devices")
        sys.exit(1)

    if args.list_devices:
        cmd_list_devices()
        return

    if args.status:
        cmd_status()
        return

    if args.ping:
        cmd_ping()
        return

    if args.set_outputs:
        cmd_set_outputs(args.set_outputs)
        return

    if args.start_helper:
        cmd_start_helper()
        return

    if args.stop_helper:
        cmd_stop_helper()
        return

    # Keine Argumente — Hilfe anzeigen
    parser.print_help()


if __name__ == "__main__":
    main()
