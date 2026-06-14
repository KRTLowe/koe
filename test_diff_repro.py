#!/usr/bin/env python3
"""
复刻客户端前缀 diff 的 bug + 修复验证。

对比 "修前"（StreamChunk 写 displayed）和 "修后"（StreamChunk 不再写 displayed）两版逻辑，
看去抖冲刷产出的气泡是否包含重复前缀。
"""

import itertools

# ── 修前版本 ──
class BuggyState:
    """修前：StreamChunk 写 displayed，和去抖循环冲突。"""
    def __init__(self):
        self.displayed = ""
        self.debounce_text = ""
        self.bubbles: list[str] = []

    def on_stream_chunk(self, response_text: str):
        # StreamChunk 更新 displayed（line 107-109）
        if response_text != self.displayed:
            self.displayed = response_text  # 推平
        self.debounce_text = response_text

    def debounce_tick(self):
        if not self.debounce_text:
            return
        chunk = self.debounce_text
        self.debounce_text = ""

        old = self.displayed
        new = chunk

        if new.startswith(old) and len(new) > len(old):
            remaining = new[len(old):].lstrip()
        else:
            remaining = new  # ← 永远落这里

        self.displayed = new  # 写回

        if remaining:
            self.bubbles.append(remaining)


# ── 修后版本 ──
class FixedState:
    """修后：StreamChunk 不碰 displayed，用 debounce_text 做 dedup。"""
    def __init__(self):
        self.displayed = ""       # 仅由去抖循环写
        self.debounce_text = ""   # acp-message dedup 的参考值
        self.bubbles: list[str] = []

    def on_stream_chunk(self, response_text: str):
        # StreamChunk: 只用 debounce_text 做 acp-message 去重，不碰 displayed
        if response_text != self.debounce_text:
            pass  # emit acp-message
        self.debounce_text = response_text

    def debounce_tick(self):
        if not self.debounce_text:
            return
        chunk = self.debounce_text
        self.debounce_text = ""

        old = self.displayed  # 上次气泡输出的完整文本
        new = chunk

        if new.startswith(old) and len(new) > len(old):
            remaining = new[len(old):].lstrip()
        else:
            remaining = new  # 首次 / 完全不匹配时走这里

        self.displayed = new  # 更新基线

        if remaining:
            self.bubbles.append(remaining)


# ── 测试序列 ──
CHUNKS = [
    "Hello",
    "Hello ",
    "Hello wor",
    "Hello world",
    "Hello world!",
    "Hello world!\n\nThis is a test.",
    "Hello world!\n\nThis is a test.\n\nAnother paragraph.",
]


def run_simulation(state_cls, label: str):
    s = state_cls()
    for chunk in CHUNKS:
        s.on_stream_chunk(chunk)
        s.debounce_tick()

    print(f"\n{'='*60}")
    print(f"  {label}")
    print(f"{'='*60}")
    for i, b in enumerate(s.bubbles):
        print(f"  Bubble {i+1}: {b!r}")

    dupes = 0
    for i in range(1, len(s.bubbles)):
        if s.bubbles[i-1] in s.bubbles[i]:
            dupes += 1
            print(f"  ⚠️  Bubble {i+1} 包含 Bubble {i} 的内容 — 重复!")
    if dupes == 0 and len(s.bubbles) > 0:
        print(f"  ✅ 无重复前缀 — 前缀 diff 正确工作")
    return s.bubbles


print("测试序列（模拟流式响应的逐 chunk 到达）:")
for i, c in enumerate(CHUNKS):
    print(f"  chunk {i+1}: {c!r}")

bug = run_simulation(BuggyState, "修前：StreamChunk 写 displayed")
fix = run_simulation(FixedState, "修后：StreamChunk 不碰 displayed")

print(f"\n{'='*60}")
print(f"  结论")
print(f"{'='*60}")
if len(bug) == len(fix):
    print(f"  两者气泡数量相同 ({len(bug)})")
else:
    print(f"  修前 {len(bug)} 个气泡 vs 修后 {len(fix)} 个气泡")

print(f"  修前：{'重复! ' if any(bug[i-1] in bug[i] for i in range(1, len(bug))) else '干净'}")
print(f"  修后：{'重复! ' if any(fix[i-1] in fix[i] for i in range(1, len(fix))) else '干净'}")
