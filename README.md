# Japan East WebSocket TTS Demo (No SDK)

使用 Azure Speech WebSocket（Japan East）直接合成语音，流式 MP3 通过 `ffplay` 播放，支持基础回调（开始/音频/结束/错误），可选 wordBoundary/bookmark/viseme 开关（默认关闭），多语种示例可在 `config.yaml` 备注中查看。

## 环境与依赖
- 系统需有 `ffplay`（随 ffmpeg）。Linux 示例：
  ```bash
  sudo apt-get update && sudo apt-get install -y ffmpeg
  ```
- Python 3.8+，依赖见 `requirements.txt`，由 `start.sh` 自动安装到 `.venv`。

## 快速开始
1) 复制并填写配置：
   ```bash
   cp config.sample.yaml config.yaml
   # 编辑 config.yaml，填入 subscription_key 或 auth_token
   ```
2) 运行脚本（自动创建 .venv 并安装依赖）：
   ```bash
   ./start.sh --text "こんにちは"
   ```
3) 同时保存文件：
   ```bash
   ./start.sh --text "hello" --save out.mp3
   ```
4) 查看可选事件：
   ```bash
   ./start.sh --text "你好" --show-events
   ```
5) 仅保存不播放（无声卡场景）：
   ```bash
   ./start.sh --text "hola" --no-play --save out.mp3
   ```

## 参数说明（start.sh -> main.py）
- `--config <path>`：配置文件路径，默认 `config.yaml`。
- `--text "..."`：要合成的文本；若省略会提示输入。
- `--save <file>`：保存音频到指定路径，建议 `.mp3`（默认输出格式为 MP3）。
- `--no-play`：不调用 ffplay，仅保存文件。
- `--show-events`：打印可选事件（wordBoundary/bookmark/viseme）。
- `--debug`：输出更多调试日志和 WS headers，便于排查。

## 配置要点（config.yaml）
- 鉴权：`auth_token`（优先）或 `subscription_key`（填其一）。
- 语音/语言：`voice`、`input_language`、`output_language`（默认日语），多语种示例已在文件底部注释。
- 输出格式：默认 `audio-24khz-48kbitrate-mono-mp3`（带宽低、音质足够）。
   - 可接受 REST 格式或 SDK 枚举名，现已原样透传给服务端（不做规范化）。
- 回调开关：`callbacks.wordBoundary/bookmark/viseme` 默认 false，需要对齐/书签/口型再开启。
- 播放/保存：`playback`（stream/file）和 `save_path` 可控，CLI 参数优先。

## 运行机制概览
- 连接：`wss://japaneast.tts.speech.microsoft.com/cognitiveservices/websocket/v1?X-ConnectionId=<guid>`。
- 发送：`speech.config` JSON -> `ssml`（含 voice + 文本）。
- 接收：`audio` 二进制分片（MP3）流式写入 ffplay 与可选文件；`turn.end` 关闭。
- 可选事件：在 `--show-events` 时输出 path 与 headers，默认不打印。

## 故障排查
- `ffplay not found`：安装 ffmpeg 或改用 `--no-play`。
- 鉴权错误：检查 `subscription_key` 或 `auth_token` 是否有效、区域是否匹配。
- 无音频输出：确认文本非空，网络可达，或尝试 `--debug` 查看路径事件。
- 无声卡/权限：使用 `--no-play --save out.mp3`，生成后用其他环境播放。

## Speech 识别（WS ASR，无 SDK）
- 功能：`main_speech.py` 直接走 WebSocket Conversation STT，先把输入音频转码为 16k/mono PCM WAV 再发送，收到 `speech.phrase` 自动关闭连接，结果写入 `out.txt`。
- 依赖：同上 Python 依赖，额外需要 `ffmpeg`（用于转码输入音频）。
- 基本用法：
   ```bash
   # 先准备 config.yaml（同上，需 subscription_key 或 auth_token；语言可配 recognition_language）
   source .venv/bin/activate
   python main_speech.py --audio out.mp3 --out out.txt --debug
   ```
   - `--audio`：任意可被 ffmpeg 解码的音频；脚本自动转成 16k WAV 再发。
   - `--out`：转写输出文件。
   - `--debug`：打印 WS 报文路径与头部，便于排查。
- 行为说明：
   - 发送顺序：`speech.config`（含 audio/wav） -> 分片音频（带 2 字节头长前缀） -> `audio.end`。
   - 接收：`speech.hypothesis` 为中间结果；`speech.phrase` 为最终结果并触发关闭；`turn.end` 视服务返回情况可能提前/随后到达。
   - 若收到多条 `speech.phrase`，仅由服务端决定（多段结果）；客户端在首个 `speech.phrase` 即关闭连接。
