"""共享信号处理器。

由 run_and_send.py 和 cli.py serve 命令共用。
每个 handler 签名: (client_id: str, data: dict) -> str | None
返回 None 表示不通知，返回字符串则作为 acp_inject 文本发送。
"""

# ── Copilot 上下文存储 ─────────────────────────────

_copilot_context: dict[str, dict] = {}
_copilot_initial_notified: set[str] = set()


def get_copilot_context(client_id: str) -> dict | None:
    """获取 copilot 长期信号的完整上下文（任务目标、窗口信息等）。"""
    return _copilot_context.get(client_id)


def clear_copilot_context(client_id: str):
    """清除 copilot 上下文。"""
    _copilot_context.pop(client_id, None)
    _copilot_initial_notified.discard(client_id)


# ── 处理器 ─────────────────────────────────────────


def visual_input_handler(client_id: str, data: dict) -> str | None:
    source = data.get("source", "unknown")
    ts = data.get("timestamp", "")
    hint = data.get("hint", "none")
    text = f"[系统] 客户端 {client_id} 报告新的视觉输入可用 (来源: {source}, 时间: {ts})"
    if hint == "view":
        text += "。你可以通过 call_client_tool 获取截图查看。"
    return text


def clipboard_handler(client_id: str, data: dict) -> str | None:
    return (
        f"[系统] 客户端 {client_id} 剪贴板内容已变更。"
        f"如需读取，请调用 call_client_tool('{client_id}', 'get_clipboard', {{}})。"
    )


_COPILOT_SHORT = (
    "[_copilot] 收到持续监测信号，仍处于活跃状态。\n"
    "信号类型: copilot_query\n"
    "如果不确定当前任务的目标或工作流，请调用 `get_copilot_context(client_id=\"{}\")` 查看完整的任务描述和窗口上下文。"
)


def copilot_query_handler(client_id: str, data: dict) -> str | None:
    question = data.get("question", "").strip()
    uia_tree = data.get("uia_tree", "")
    mode = data.get("mode", "single")
    window_rect = data.get("window_rect", {})
    window_hwnd = data.get("window_hwnd", "")
    screenshot_path = data.get("screenshot_path")

    # 首次发完整长版 + 保存上下文；后续只发短版
    is_initial = client_id not in _copilot_initial_notified
    _copilot_initial_notified.add(client_id)

    # 保存上下文（供 get_copilot_context 工具查询）
    _copilot_context[client_id] = {
        "question": question,
        "mode": mode,
        "window_rect": window_rect,
        "window_hwnd": window_hwnd,
        "screenshot_path": screenshot_path,
    }

    if not is_initial and mode == "continuous":
        return _COPILOT_SHORT.format(client_id)

    # ── 首次 / 单次模式：完整信息 ─────────────────

    x = window_rect.get("x", 0)
    y = window_rect.get("y", 0)
    w = window_rect.get("width", 0)
    h = window_rect.get("height", 0)

    lines = [f"🧑 **用户提问**: {question}"]
    lines.append(f"⚡ **模式**: {'持续监测' if mode == 'continuous' else '单次查询'}")

    if uia_tree:
        lines.append(f"\n📋 **当前窗口结构**:\n```\n{uia_tree[:3000]}\n```")

    if window_rect:
        lines.append(f"\n📐 **窗口屏幕坐标**: x={x} y={y} width={w} height={h}")
        lines.append(f"  截图时使用: take_screenshot(x={x}, y={y}, width={w}, height={h})")

    if window_hwnd:
        lines.append(f"\n🪟 **窗口 HWND**: {window_hwnd}（输入前用此值激活窗口）")

    if screenshot_path:
        lines.append(f"\n📷 **截图路径**: {screenshot_path}")

    if mode == "continuous":
        # 持续监测 —— 信号驱动迭代，Kaya 每次收到信号执行一次操作
        lines.append(
            "\n\n🔄 **持续监测**（信号驱动轮询）:\n"
            "你每次收到此信号时执行一次操作。工作流：\n"
            "```\n"
            "1. 确认信号活跃: get_signal_status(client_id='{client_id}', signal_name='copilot_query')\n"
            "   如果返回 inactive → 停止，回复\"监测已结束\"\n"
            "2. 截图 + OCR:\n"
            f"   - take_screenshot(x={x}, y={y}, width={w}, height={h})\n"
            "   - 用 ocr_region 读文字\n"
            "3. 根据当前状态决定下一步做什么（输入/点击/按键）\n"
            "4. 执行操作前先激活窗口:"
        )
        if window_hwnd:
            lines.append(
                f"   - activate_window(hwnd={window_hwnd})\n"
                "5. 执行操作:\n"
                f"   - type_text / mouse_click / key_press\n"
            )
        else:
            lines.append(
                "   - 无需激活（无 HWND）\n"
                "5. 执行操作:\n"
                f"   - type_text / mouse_click / key_press\n"
            )
        lines.append(
            "6. 结束这轮，等待下一次 copilot 信号\n"
            "```\n"
            "⚠️ 每轮只做一次操作，不要自己循环。下一轮信号会自动触发。\n"
            "⚠️ 如果不确定任务目标，可调用 get_copilot_context(client_id='{client_id}') 查看。"
        )
    else:
        lines.append(
            "\n\n⚡ **行动指令**:\n"
            "1. 先分析 UIA 树能否直接回答问题。如果能，直接回复并在末尾标注 `[source: uia]`。\n"
            f"2. 如果不能，调用 call_client_tool(client_id='{client_id}', tool_name='take_screenshot', arguments={{\"x\": {x}, \"y\": {y}, \"width\": {w}, \"height\": {h}}})"
            " 截取窗口区域图。\n"
            "3. 从 tool_result 里提取本地路径，再用 ocr_region 读文字。\n"
            "4. 如果 OCR 不够（如图标/按钮/布局判断），重新截图结合坐标分析。\n"
            f"5. 需要对窗口输入时，先调用 activate_window(hwnd={window_hwnd}) 激活窗口，再执行 type_text / mouse_click / key_press。\n"
            "6. **完成后必须回复一段文字**，总结你看到了什么、做了什么，末尾标注 `[source: ocr]`。"
        )

    return "\n".join(lines).format(client_id=client_id)


def check_acp_health_handler(client_id: str, data: dict) -> str | None:
    """诊断 opencode serve 进程是否健康（无阻塞，纯即时检查）。

    返回格式:
      HEALTH:healthy:<detail>   — 进程存在
      HEALTH:dead:<reason>      — 进程不存在
    """
    import subprocess

    result = subprocess.run(
        ["pgrep", "-f", "opencode serve"],
        capture_output=True, text=True, timeout=5,
    )
    pids_text = result.stdout.strip()
    if not pids_text:
        return "HEALTH:dead:no opencode serve process found"

    pids = [int(p) for p in pids_text.split() if p.strip()]

    details = []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat") as f:
                fields = f.read().split()
                state = fields[2]        # R/S/D/Z/T
                utime = int(fields[13])
                stime = int(fields[14])
                rss_pages = int(fields[23])
                rss_mb = rss_pages * 4 // 1024
            details.append(f"pid={pid} state={state} utime={utime} stime={stime} RSS={rss_mb}MB")
        except Exception:
            details.append(f"pid={pid} stat unreadable")

    return f"HEALTH:healthy:{'; '.join(details)}"


def register_all(tool_registry):
    """在 tool_registry 上注册所有默认信号处理器。"""
    tool_registry.register_signal_handler("visual_input_available", visual_input_handler)
    tool_registry.register_signal_handler("clipboard_changed", clipboard_handler)
    tool_registry.register_signal_handler("copilot_query", copilot_query_handler)
    tool_registry.register_signal_handler("check_acp_health", check_acp_health_handler)
