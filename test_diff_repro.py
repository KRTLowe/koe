#!/usr/bin/env python3
"""
复刻客户端前缀 diff 的 bug：逐 chunk 模拟 StreamChunk + 去抖冲刷两条路径，
观察每次去抖后气泡内容是否包含了重复前缀。
"""

import time

# ── 状态（对应 AppState） ──
displayed = ""          # state.displayed — 既是 StreamChunk 的 emit 防重标记，也是去抖的 diff 基线
debounce_text = ""      # state.debounce_text — 累积的最新 response_text
debounce_last = 0.0     # state.debounce_last — 最后一次 chunk 时间
bubbles: list[str] = [] # 产出的气泡内容


def on_stream_chunk(response_text: str, now: float):
    """复刻 acp_runtime.rs StreamChunk handler (lines 105-116)"""
    global displayed, debounce_text, debounce_last

    # ---- StreamChunk 的 displayed 更新（line 107-109） ----
    # 仅在 text 真正变化时才 emit acp-message
    if response_text != displayed:
        displayed = response_text  # !!! 这里已经把 displayed 推到最新 !!!
        # (emit acp-message — 模拟中不处理)
        # print(f"  [StreamChunk] displayed 更新为 {response_text!r}")

    # ---- 无条件的 debounce 状态更新（line 114-116） ----
    debounce_text = response_text
    debounce_last = now
    # print(f"  [StreamChunk] debounce_text={response_text!r}")


def debounce_tick(now: float):
    """复刻 lib.rs 后台 1.5s 去抖冲刷 (lines 858-914)"""
    global displayed, debounce_text, bubbles

    # 1.5s 去抖判断
    if now - debounce_last <= 1.5:
        return

    if not debounce_text:
        return

    chunk_text = debounce_text
    debounce_text = ""  # std::mem::take

    new_display = chunk_text
    old_display = displayed  # 从 AppState 读出

    # 前缀 diff（line 880-884）
    if new_display.startswith(old_display) and len(new_display) > len(old_display):
        remaining = new_display[len(old_display):].lstrip()
        diff_mode = "diff"
    else:
        remaining = new_display
        diff_mode = "full"

    # 更新 displayed（line 886）
    displayed = new_display

    # 分块创建气泡（简化：不分块，整段出一个）
    if remaining:
        bubbles.append(remaining)
        print(f"  → 气泡产出 [{diff_mode}] remaining={remaining!r}")
        print(f"    (displayed={displayed!r}, old_display={old_display!r})")
    else:
        print(f"  → 跳过（空 remaining）")


def simulate():
    global displayed, debounce_text, debounce_last, bubbles

    print("=== 模拟流式响应：逐 chunk 到达 ===\n")

    # chunk 序列：模拟 ACP 桥流式回来的增量
    chunks = ["He", "Hel", "Hello", "Hello ", "Hello wor", "Hello world", "Hello world!", "Hello world!\n\nThis is a test.", "Hello world!\n\nThis is a test.\n\nAnother paragraph."]

    t = 0.0
    for i, chunk in enumerate(chunks):
        print(f"\n--- Chunk {i+1}: {chunk!r} (t={t:.1f}s) ---")

        # 1) StreamChunk 处理
        on_stream_chunk(chunk, t)

        # 2) 模拟去抖 tick（每 chunk 后 tick 一次，t 推进 > 1.5s）
        t += 2.0  # 模拟时间过了 2s，满足去抖条件
        print(f"  [Tick at t={t:.1f}s] debounce_text={debounce_text!r}, displayed={displayed!r}")
        debounce_tick(t)

    print(f"\n=== 气泡内容列表 ===")
    for i, b in enumerate(bubbles):
        print(f"  Bubble {i+1}: {b!r}")

    print(f"\n=== 分析 ===")
    if len(bubbles) > 1:
        for i in range(1, len(bubbles)):
            prev = bubbles[i-1]
            curr = bubbles[i]
            if prev in curr:
                print(f"  ⚠️ Bubble {i+1} 包含 Bubble {i} 的内容 — 重复前缀!")
            else:
                print(f"  ✅ Bubble {i+1} 无重复")
    else:
        print(f"  ❓ 只有一个气泡，无法判断重复")


if __name__ == "__main__":
    simulate()
