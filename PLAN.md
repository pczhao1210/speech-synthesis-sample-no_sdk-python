# Japan East WebSocket TTS Demo (No SDK, MP3 + ffplay)

## 目标
- 使用 Azure Speech WebSocket (Japan East `japaneast`) 直接合成语音，不依赖官方 SDK。
- 输入文本 -> 生成 SSML -> 发送 `speech.config` + `ssml` -> 流式接收 MP3 音频。
- 默认用 `ffplay` 边收边播；可选仅保存文件。
- 基础回调默认启用：开始 / 音频中 / 结束 / 错误。可选回调（wordBoundary/bookmark/viseme）保留开关，默认关闭。
- 提供多语种示例语音与示例文本，便于快速切换。

## 架构与流程
1) 读取配置 (`config.yaml`)，合并 CLI 参数（CLI > config > 默认）。
2) 鉴权：使用订阅密钥或预先获取的 Bearer token（STS：`https://<region>.api.cognitive.microsoft.com/sts/v1.0/issueToken`）。
3) 建立 WebSocket：`wss://japaneast.tts.speech.microsoft.com/cognitiveservices/websocket/v1`，附 `X-ConnectionId` 和鉴权参数。
4) 发送 `speech.config`（JSON，指定 `outputFormat` 与 metadata options）。
5) 发送 `ssml`（指定 voice + 文本/locale）。
6) 事件路由：基础事件->播放/保存；可选事件按开关记录日志。
7) 关闭：收到 `turn.end` 或错误时清理 WS 与播放器。

## 计划的文件结构
- `PLAN.md`：本计划与设计。
- `config.yaml`：用户填充的配置模板（含回调开关与多语种备注）。
- `requirements.txt`：Python 依赖（websocket 客户端、requests、pyyaml、click/argparse 等）。
- `start.sh`：入口脚本，解析参数后调用 `python main.py`。
- `main.py`：核心逻辑（读取配置/参数、构造 WS 消息、处理事件、流式播放/保存）。
- `README.md`：使用说明、ffplay 安装、运行示例、常见问题。
- （可选）`utils/`：拆分播放、日志、配置解析等模块。

## 配置说明 (`config.yaml` 模板要点)
- `region`: `japaneast`（默认）。
- `subscription_key`: "<填入订阅密钥>"（或留空改用 `auth_token`）。
- `auth_token`: "<可选，外部获取的 Bearer token>"（若填，则优先 token）。
- `voice`: 默认 `ja-JP-NanamiNeural`（可换见多语种表）。
- `input_language` / `output_language`: 默认 `ja-JP`。
- `output_format`: `audio-24khz-48kbitrate-mono-mp3`（方案 A，低带宽，音质足够）。
- `endpoint_override`: 可选自定义 WS endpoint。
- `playback`: `stream`(默认，用 ffplay) / `file`(仅保存)。
- `save_path`: 可选输出文件路径（为空则不保存）。
- `callbacks`: 
  - `wordBoundary`: false (需要文本高亮/对齐时设 true)
  - `bookmark`: false (需要在 SSML 中用 <bookmark> 对齐外部事件时设 true)
  - `viseme`: false (数字人/唇形同步需要时设 true)
- `examples`（备注用）：列常用多语种语音与示例文本，便于切换。

## 多语种语音与示例文本（备注/参考）
- 日语：`ja-JP-NanamiNeural`，文本示例：「こんにちは、これは日本語の音声合成デモです。」
- 英语(美式)：`en-US-AriaNeural`，示例：“Hello, this is a WebSocket TTS demo.”
- 中文(简体)：`zh-CN-XiaoxiaoNeural`，示例：“你好，这是一个语音合成示例。”
- 韩语：`ko-KR-SunHiNeural`，示例：“안녕하세요, 이것은 TTS 데모입니다.”
- 西语(西班牙)：`es-ES-ElviraNeural`，示例：“Hola, esta es una demostración de TTS.”

## 依赖
- 系统：`ffplay`（随 ffmpeg）。Linux 示例：`sudo apt-get update && sudo apt-get install -y ffmpeg`
- Python：写入 `requirements.txt`（示例）
  - `websocket-client` (或 `websockets`)
  - `PyYAML`
  - `requests`
  - `click` 或 `argparse`
  - 可选：`python-dotenv`（若需 env 加载），`loguru` 或标准 logging

## 运行方式（预期）
- 安装依赖：`pip install -r requirements.txt`
- 填写 `config.yaml`（至少 region + 鉴权 + voice）。
- 播放示例：`./start.sh --text "こんにちは"`
- 同时保存文件：`./start.sh --text "hello" --save out.mp3`
- 打开可选事件日志：`./start.sh --text "你好" --show-events`
- 仅保存不播放：`./start.sh --text "hola" --no-play`

## 协议细节（实现参考）
- WS URL: `wss://<region>.tts.speech.microsoft.com/cognitiveservices/websocket/v1`
- `speech.config` headers：`Path: speech.config`, `Content-Type: application/json`, `X-RequestId: <guid>`
- `speech.config` body (示例)：
  ```json
  {"context":{"system":{"name":"custom-ws-client","version":"1.0"},"os":{"platform":"Linux"}},"synthesis":{"audio":{"metadataoptions":{"sentenceBoundaryEnabled":false,"wordBoundaryEnabled":false},"outputFormat":"audio-24khz-48kbitrate-mono-mp3"}}}
  ```
- `ssml` headers：`Path: ssml`, `Content-Type: application/ssml+xml`, `X-RequestId: <same-guid>`, `X-Timestamp: <ISO>`
- `ssml` body 示例：
  ```xml
  <speak version="1.0" xml:lang="ja-JP" xmlns="http://www.w3.org/2001/10/synthesis">
    <voice name="ja-JP-NanamiNeural">こんにちは、これは日本語の音声合成デモです。</voice>
  </speak>
  ```
- 服务器返回：`turn.start` -> `audio`(binary MP3) -> `turn.end`；若启用可选事件，会有对应路径的 JSON/text 帧。

## 播放策略（方案 A：ffplay）
- 边收边播：将音频分片写入 ffplay stdin 管道（如 `ffplay -autoexit -nodisp -i -`）。
- 降级：若 ffplay 不可用或无声卡，提示改用 `--no-play` 仅保存。
- 保存：可选将分片写入文件（MP3 直接合并二进制流即可）。

## 错误与超时处理
- 连接/握手超时：设定超时并重试提示。
- 无音频超时：若长时间无 `audio` 分片，关闭 WS 并报错。
- 子进程异常：ffplay 非 0 退出时提示并降级为仅保存。
- 鉴权失败：输出 HTTP/WS 返回的错误码与消息。

## 日志与调试
- 默认：简要日志（连接、发送、分片计数/进度、完成/错误）。
- `--debug`：打印 WS headers / Path / event 路由。
- 可选事件开启时，只打印摘要避免阻塞音频处理。

## 后续扩展（可选）
- 支持 `/websocket/v2` 文本流式输入。
- 增加重试与指数退避策略。
- 增加并发多请求队列。
- 增加本地缓存/文件切片校验。
