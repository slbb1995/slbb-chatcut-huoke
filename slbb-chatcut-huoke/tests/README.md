# 维护测试与历史缺陷记录

本目录存放离线回归测试与历史缺陷记录（不进入日常剪辑 Agent 的运行时上下文）。

## 运行离线回归

从 Skill 根目录执行：

```bash
python3 -B -m unittest discover -s tests -v
python3 -B tests/run_regression.py --report /tmp/slbb-chatcut-huoke-regression.json
```

依赖本机 `ffmpeg` / `ffprobe`，使用隔离合成视频与临时目录，不打开 ChatCut、不触碰真实素材。维护验证须区分：自动测试、真实剪辑验收、人工听看确认与未测宿主，绝不把离线单测当作真实剪辑通过。

## 历史缺陷记录

### HUOKE-001 · 2026-11-06 · 完成状态缺少技术证据
- 复现：已有预览批准后，非空伪 MP4 可被 `finish` 标为 `completed`。
- 固化修复：`run_state.py finish` 强制当场完整解码 + 规格/时长/SHA-256 绑定；`summary` 检测文件替换或缺失返回 `needs_reverification`；由 `tests/test_finish.py` 14 项用例锁定。

### HUOKE-002 · 2026-11-04 / 2026-11-10 · ASR 词尾微越界（1~10ms）阻塞 Script
- 固化修复：新增 `scripts/clamp_transcript_tail.py`（≤500ms 自动收回，>500ms 拒绝静默截断），由 `tests/test_v3_gates.py` 锁定。

### HUOKE-003 · 2026-11-03 · 成片真峰值 0.0dBFS 爆音漏出
- 固化修复：`scripts/verify_export.py` 新增 `--audio-check`（`ebur128` 真峰值 `≤-1.0 dBTP` + `silencedetect`），由 `tests/test_v3_gates.py` 锁定。

### HUOKE-004 · 2026-11-04 / 2026-12-02 · 手算小窗 0.2s 闪切、纯视频误传 `muted` 与 `maxLines`/空卡破坏
- 固化修复：新增 `scripts/calc_sync.py`、`scripts/check_captions.py`，并在 `scripts/chatcut_mcp.py` 的 `check_calls` 层硬拦截 `maxLines` 与空文本 `set_card_text`，由 `tests/test_v3_gates.py` 锁定。
