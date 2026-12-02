# voice-dictation

Linux 桌面中文听写：**按住左 Alt 说话，悬浮窗显示文字预览；松开后将最终文字输入到原窗口。**

支持两种模式，通过 `DICTATE_MODE` 选择，默认 `cloud`，出错时不会自动切换模式。

| 模式 | 火山引擎 API：`cloud`（默认） | 本地转写：`local` |
|---|---|---|
| 识别服务 | 豆包流式语音识别模型 2.0 小时版 | SenseVoice int8 / sherpa-onnx，CPU 推理 |
| 文字预览 | 边录边传，接收云端流式结果 | 定时对本地录音重新识别；SenseVoice 本身为非流式模型 |
| 网络和费用 | 听写音频上传火山引擎，需要联网，可能按平台规则计费 | 模型下载后可离线使用，无 API 费用 |
| 配置 | 语音服务 API Key | 额外推理依赖及约 230MB 模型，无需 Key |

两种模式都只在松手后粘贴最终文字，不保存录音、不记录转写正文或密钥。单次录音最多 60 秒，松手后最多等待 30 秒；错误提示显示 5 秒后自动收起。云端模式不加载本地模型，本地模式不读取云端 Key、不调用 API。

## 环境与首次安装

- Linux + **X11 会话**；Ubuntu 登录时选择 **Ubuntu on Xorg**。Wayland 无法支持这里的全局按键监听和模拟粘贴。
- Python 3.9+（带 venv）或 conda，以及麦克风。
- 安装脚本会安装系统和 Python 依赖，并配置 systemd 用户服务随图形会话启动。

在仓库目录执行其中一种：

```bash
# 默认：火山引擎 API；先完成下面的云端 Key 配置
./install.sh

# 本地转写：安装额外依赖、下载并校验模型
DICTATE_MODE=local ./install.sh
```

本地安装只在下载依赖与模型时需要联网。云端安装不下载模型；Key 尚未配置时只完成安装，暂不启动。安装器会将所选模式写入用户服务；如果曾用 `systemctl --user edit` 设置模式，已有覆盖文件优先。

## 火山引擎 API 配置

1. 登录[豆包语音控制台](https://console.volcengine.com/speech/new)，完成账号要求的认证，开通**豆包流式语音识别模型 2.0 小时版**，确认额度、余额和当前计费规则。
2. 在新版控制台“API Key 管理”创建具有语音服务权限的 API Key。它不是火山通用 AccessKey / SecretKey，也不是方舟聊天模型 API Key。
3. 本程序使用资源标识 `volc.seedasr.sauc.duration` 和优化双向流式接口 `bigmodel_async`；需要能访问 `openspeech.bytedance.com:443`。
4. 在本机创建个人配置文件，并在编辑器中填写密钥：

   ```bash
   mkdir -p ~/.config/voice-dictation
   chmod 700 ~/.config/voice-dictation
   (umask 077; touch ~/.config/voice-dictation/volcengine.json)
   chmod 600 ~/.config/voice-dictation/volcengine.json
   nano ~/.config/voice-dictation/volcengine.json
   ```

   ```json
   {"api_key": "在本机编辑器填写语音服务API Key"}
   ```

   文件必须属于当前用户，且不允许其他用户访问；程序拒绝符号链接。不要将密钥放入命令行、聊天或仓库。

已有安装升级到云端模式时，补装当前依赖，再预检：

```bash
.venv/bin/python -m pip install -r requirements.txt
DICTATE_MODE=cloud .venv/bin/python -I dictate.py --check-config
```

云端预检只检查配置格式和文件权限，不联网、不录音，不能证明 Key 已获授权或额度充足。`55000000` 表示服务端暂时异常，不能据此判断额度不足；日志中的请求 ID / Logid 可用于排查。

官方参考：[火山引擎协议、鉴权及流式接口](https://docs.volcengine.com/docs/doubao-voice/large-model-streaming-automatic-speech-recognition-api-1?lang=zh)。

## 本地转写配置

已有安装保留了模型时，可以直接复用；本地模式无需配置 API Key。

```bash
.venv/bin/python -m pip install -r requirements.txt -r requirements-local.txt
./download_model.sh
DICTATE_MODE=local .venv/bin/python -I dictate.py --check-config
```

模型保存在 `models/sense-voice/model.int8.onnx` 和 `models/sense-voice/tokens.txt`，约 230MB。下载脚本校验 SHA-256，已有完整模型时不会重复下载。预检会检查本地依赖并加载模型，不联网、不打开麦克风；依赖缺失、模型缺失或加载失败时明确报错。

本地使用 4 个 CPU 推理线程，约每 0.35 秒重新识别当前音频段来更新预览，长句会切段冻结前文。它是定时重识别预览，速度取决于 CPU；取消时会等待已经开始的单次推理返回，之后丢弃结果。

官方参考：[sherpa-onnx SenseVoice](https://k2-fsa.github.io/sherpa/onnx/sense-voice/index.html)。

## 切换模式与启动

对已经安装的 systemd 用户服务，先完成目标模式配置，再编辑覆盖文件：

```bash
systemctl --user edit voice-dictation.service
```

切到本地时写入：

```ini
[Service]
Environment=DICTATE_MODE=local
```

切回火山引擎 API 时，将同一项改为 `Environment=DICTATE_MODE=cloud`。保存后执行：

```bash
systemctl --user daemon-reload
systemctl --user restart voice-dictation.service
```

只想临时手动运行时，先停止后台服务，再选择一种启动命令；程序有单实例锁，已有实例运行时新进程会退出。

```bash
systemctl --user stop voice-dictation.service
DICTATE_MODE=local ./run.sh
# 或：DICTATE_MODE=cloud ./run.sh
```

手动运行用 `Ctrl+C` 停止。恢复后台服务用 `systemctl --user start voice-dictation.service`，它会继续使用服务配置中的模式。配置检查失败返回状态码 78；正常启动缺少配置时也会说明原因后退出，不会自动切换到另一模式。

## 使用

| 操作 | 效果 |
|---|---|
| 按住左 Alt 超过 0.25 秒 | 开始听写，显示波形和文字预览 |
| 松开左 Alt | 等待最终结果并输入原窗口 |
| 短按 Alt、Alt+Tab 等组合键 | 保留普通快捷键行为，不开始听写 |
| 录音中按其他键 | 取消本次听写，不输入文字；云端停止继续上传 |
| 转写结束前再次长按 Alt | 保留上次结果并提示等待，不叠加识别任务 |
| 返回时已切换到其他窗口 | 结果复制到剪贴板，提示手动粘贴 |

同一窗口内切换光标位置无法可靠检测，等待结果时请保持输入位置。云端从开始听写即上传，取消前已发送的音频仍可能计费；不自动重试。两种模式的音频处理积压均有上限，处理跟不上时会取消并提示。

状态和错误记录在 `dictation.log`。错误、空结果和手动粘贴提示会自动收起，旧计时器不会隐藏新录音。USB 麦克风断线后会尝试恢复，可用 `DICTATE_MIC` 指定录音源名称匹配。

## 验证

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m py_compile dictate.py
bash -n install.sh
```

离线测试覆盖模式选择、依赖与配置错误、流式收发、本地重识别预览、取消和迟到结果、提示自动收起。另已用合成音频验证真实云端 API 与本地模型均可在结束录音前显示预览并返回最终结果，Qt 无屏幕模式验证了提示收起。真人麦克风、实际桌面粘贴和计费金额未在本轮重新验证。

首次使用建议先录 3–5 秒普通测试语句，检查预览、最终文字、原窗口粘贴和切窗复制，再测试长句。

## 许可

MIT。
