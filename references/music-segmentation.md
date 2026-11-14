# 音频分析与切分

## 本地分析

运行 [music_audio.py](../scripts/music_audio.py)。分析需要 NumPy 和 FFmpeg（系统命令或 imageio-ffmpeg）。在 Windows 本机优先用已验证的隔离环境 `%LOCALAPPDATA%/Codex/Skills/seedance-music-visual/Scripts/python.exe`。在命令中用该路径代替 `python`，并用脚本绝对路径代替 `music_audio.py`。其他机器可用独立 venv，并在该环境运行 `python -m pip install numpy imageio-ffmpeg`。切分规划只依赖 Python 标准库，导出还需 FFmpeg。工具不发送音频。

```text
python music_audio.py analyze "<源音频>"
python music_audio.py transcribe "<源音频>" --model small
python music_audio.py plan "<临时切分输入.json>"
python music_audio.py export "<源音频>" "<临时切分结果.json>" "<新的 MP3 文件夹>"
```

把 analyze、transcribe 和 plan 的标准输出保存为 UTF-8 临时 JSON。Windows PowerShell 旧版可用 `Out-File -Encoding utf8`，脚本接受 UTF-8 BOM。分析输出含可核对的母带哈希、解码采样数、标签、速度估计、候选节拍和起音，以及每秒 RMS。识别节拍与明显瞬态后，通过核听或可验证标注确认强拍、小节相位、速度变化、重复和编曲变化。速度只在适用的区间描述。将前奏、主歌、导歌、副歌、间奏、桥段和尾奏标在母带时间轴，按实际结构命名。可选用 [All-In-One Music Structure Analyzer](https://github.com/mir-aidj/all-in-one) 估算强拍、曲式边界和标签，再核对真实音乐。本地工具用频谱起音检测与自相关估计主导速度和节拍相位。拍点是待核对的候选。变速、自由速度和复杂切分可用分段听辨、用户拍点或其他音乐分析工具补充。

## 整句保护

1. 先找用户给的歌词、同版本时间码（LRC/SRT 等）或可核对的歌词。把文本与这份录音对齐，包括反复、加唱、合唱叠句、连读、长音和残响。同一首的另一录音或简单 LRC 通常只能提供线索。
2. 缺少时间码时，运行工具的 transcribe 命令生成候选。它在本地用 [faster-whisper](https://github.com/SYSTRAN/faster-whisper#word-level-timestamps) 生成词级时间。可用 `--language zh` 指定已知语言。缺少依赖时在该隔离环境运行 `python -m pip install faster-whisper`，首次使用模型名称会下载权重，也可传入本地模型目录。已有可用的歌词对齐工具时可直接使用其结果。歌唱、人声重叠和强伴奏会降低转录质量。按实际歌唱语义与气口合并成完整句，核听每个拟切点前后，确认上一整句（含必要延音）结束且下一句尚未进入。主文档保留句 ID、保护范围与来源。检测不到人声时需用其他证据确认纯器乐。
3. 将整句（包括句内停顿）的连续范围写入 `protected`。若不确定边缘，为保护区留出可核听的余量。叠唱句的覆盖范围取并集。不能验证的区域记录为待确认，可先完成音乐地图、视觉提案和暂定候选，给出所需的歌词时间码或具体待核听区间。只把已经核实的纯器乐或完整人声保护范围提交最终规划。

## 切点与模型

候选切点来自可验证的句间空隙、曲式转折、小节强拍、和声/配器变化与起音。优先在句间选择附近实际合适的音乐落点，并记录理由。强拍与安全切点错开时，把强拍记录为片内视觉事件。换段点可作为片内事件。留出足够的候选，以便规划器为全曲寻找连续覆盖。已核听且应单独成片的曲式边界，填入可选的 `required_cuts`（母带秒数数组，每个值也须列在 `candidates`）。

确认目标模型、实际模式和参考音频限制。普通 Seedance 2.5 先尝试 ≤15 秒，必要时在上限内延长保留完整句。平台上限以当前界面或 [Seedance 能力参考](capabilities-and-limits.md) 为准。存在超过上限的连续保护区或无可行路径时，先检查附近候选和歌词边界；仍无解则记录冲突范围，给出可容纳的模式或画面分次生成后用母带合成的方案，保留完整歌词句。短过视频生成下限的片段按[音乐片段提示词](music-production.md#音乐片段提示词)的剪辑方式处理。

## 工具输入和核验

将实际数据填入临时 JSON。以下示例假设是 28 秒的录音，中间有两句人声。

```json
{
  "frames": 1344000,
  "source_sha256": "此处使用 analyze 输出的实际哈希",
  "preferred_seconds": 15,
  "preferred_min_seconds": 4,
  "max_seconds": 30,
  "lyrics_status": "verified",
  "protected": [{"start": 2, "end": 7.4}, {"start": 8, "end": 13.4}],
  "candidates": [
    {"time": 7.6, "quality": 0.8, "reason": "句间呼吸与配器起音"},
    {"time": 14, "quality": 1, "reason": "人声完整收尾后的小节强拍"},
    {"time": 21, "quality": 0.6, "reason": "鼓组变化"}
  ]
}
```

纯器乐用 `"lyrics_status": "instrumental"` 和空保护列表。候选质量在 0–1，确认的安全曲式转折可给最高分，其次是强拍或清晰的完整句边界。规划器从已给候选中优先减少超过首选时长的片段，再减少过短片段，并比较候选质量。使用 48 kHz 整数采样边界，区间为前闭后开。确认分段有音乐意义后再导出。需要沿用已有 ID 时，可在导出前将对应片段的 `id` 换回其已有唯一编号，保留采样范围。

首次可导出到 `音频片段/`。修订时使用新的文件夹，核验后在主文档切换链接。导出器检查同一源文件、完整覆盖、时长上限和歌词保护范围，逐个回读 MP3 并验证解码采样数。MP3 是生成参考，精确拼接始终使用原始母带。核对文件数量和试听关键接缝后，把编号、范围、切点依据、文件路径和状态更新到主文档。
