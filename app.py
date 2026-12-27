"""L1-PC-024《串口调试助手上位机》主程序入口。

职责说明（对应架构图 DAG 最顶层装配点）：
1. 在创建 Tk 窗体前启用 Windows 高分屏 DPI 感知，确保高分屏字迹清晰锐利；
2. 创建多线程串口调度核心 `SerialManager`；
3. 安全探测并注册内置零硬件虚拟单片机 `VIRTUAL-MCU`（来自 `sim_and_tests.virtual_mcu`），
   使电脑未插任何硬件时也能一键体验 4 通道实时波形、LED 闭环控制与避坑故障演示；
4. 启动 `MainWindow` 桌面图形界面并进入 Tk 事件主循环。

命令行参数示例：
    python.exe app.py                       # 正常启动（默认预选 VIRTUAL-MCU）
    python.exe app.py --auto-connect-sim    # 启动后自动连接虚拟单片机演示
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tkinter as tk
from typing import Optional, Sequence

# 确保从任意工作目录启动 app.py 都能正确定位项目根模块
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.models import SerialConfig, VIRTUAL_MCU_PORT
from core.serial_manager import SerialManager
from ui.main_window import MainWindow
from ui.theme import enable_high_dpi


def create_serial_manager(
    *,
    sim_rate_hz: int = 50,
    sim_output_mode: str = "binary",
) -> SerialManager:
    """创建并装配 SerialManager，同时注册内置虚拟单片机（若仿真模块可用）。"""
    manager = SerialManager(max_queue_size=4096)

    # 在入口处通过依赖注入注册虚拟单片机，保持 core/ 与 ui/ 对 sim_and_tests/ 零硬耦合
    try:
        from sim_and_tests.virtual_mcu import VirtualMCUTransport

        def _virtual_mcu_factory(cfg: SerialConfig) -> VirtualMCUTransport:
            return VirtualMCUTransport(
                cfg,
                sample_rate_hz=sim_rate_hz,
                output_mode=sim_output_mode,
            )

        manager.register_virtual_transport(
            VIRTUAL_MCU_PORT,
            "内置零硬件虚拟单片机 (4通道波形+LED闭环)",
            _virtual_mcu_factory,
        )
    except ImportError:
        # 若用户裁剪了 sim_and_tests 目录，程序仍可作为纯物理串口调试助手正常运行
        pass

    return manager


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """解析可选命令行启动参数。"""
    parser = argparse.ArgumentParser(
        prog="L1-PC-024 串口调试助手上位机",
        description="工业级多通道串口调试、波形监测与单片机闭环控制上位机",
    )
    parser.add_argument(
        "--auto-connect-sim",
        action="store_true",
        help="启动后自动连接内置虚拟单片机 VIRTUAL-MCU，适合答辩一键演示",
    )
    parser.add_argument(
        "--sim-rate",
        type=int,
        default=50,
        help="内置虚拟单片机初始采样上报频率 (Hz)，默认 50",
    )
    parser.add_argument(
        "--sim-mode",
        choices=("binary", "csv", "mixed"),
        default="binary",
        help="内置虚拟单片机初始输出协议格式，默认 binary",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=None,
        help="手动指定界面缩放倍率（0.75~3.0，默认自动按显示器 DPI 与可用工作区自适应）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """主入口函数。"""
    args = parse_args(argv)

    # 必须在创建 tk.Tk() 之前开启高 DPI 感知
    enable_high_dpi()

    manager = create_serial_manager(
        sim_rate_hz=max(1, min(1000, int(args.sim_rate))),
        sim_output_mode=args.sim_mode,
    )

    root = tk.Tk()
    app = MainWindow(
        root,
        manager,
        auto_connect_sim=bool(args.auto_connect_sim),
        scale_override=args.scale,
    )

    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.close()
    finally:
        # 双重保险：确保后台串口守护线程在任何退出路径下都被干净关闭
        try:
            manager.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
