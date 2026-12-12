# Agent Chat

在手机上用的 Agent 聊天网页（PWA）。它不自己跑 Agent，只是这台 Mac 上 tmux 会话的一个窗口：
网页和终端（比如 Termius）操作的是同一个 tmux 会话，关掉网页不影响 Agent。
支持 Claude Code、Codex、CodeBuddy、Pi Coding Agent，也能开一个普通 Shell 会话。

> **先看清楚再装**：登录网页的人可以在这台 Mac 上执行任意命令（Shell 会话就是远程终端），
> Agent 默认以免确认模式启动（Claude `bypassPermissions`、Codex `danger-full-access`、CodeBuddy `-y`，Pi 默认用当前用户权限执行工具）。
> 服务只接受本机和 Tailscale 网络里的访问（局域网和公网的请求一律拒绝），不要用别的方式把它暴露到公网。

## 安装

需要：macOS、[Homebrew](https://brew.sh)、[Tailscale](https://tailscale.com)（Mac 和手机登录同一个账号），以及至少一个已登录好的 Agent 命令行（`claude` / `codex` / `codebuddy` / `pi`）。Pi 安装及登录见 [官方快速上手](https://docs.pi.dev/latest/quickstart)。

使用 Claude 模型自动同步时，需在仓库目录用 Node.js 和 npm 安装 Claude Agent SDK，首次安装或依赖更新后运行 `npm ci --omit=optional --ignore-scripts`。SDK 使用本机已登录的 Claude Code。

```bash
brew install tmux python
git clone https://github.com/jacob20200514/Agent-chat.git ~/agent-chat
~/agent-chat/agentchat install
```

装完会直接打印访问地址，形如 `http://100.x.x.x:18795`（这台 Mac 的 Tailscale 地址）。在登录了同一个 Tailscale 账号的手机或电脑上打开它即可，不需要在 Tailscale 后台做任何配置。iPhone 上用 Safari 打开后可以"添加到主屏幕"。以后想再看地址：`agentchat url`。

- `agentchat install` 会生成并加载 LaunchAgent `com.openclaw.agent-chat`（开机自启、崩溃自动拉起），并把 `agentchat` 命令链接到 `~/.local/bin`。移动了仓库目录或换了 Python 后重新运行一次。
- 地址是 `http://` 不是 `https://`：Tailscale 设备之间的流量本身是加密的，所以不需要证书。服务只回应"从 Tailscale 地址发来、发往本机 Tailscale 地址、并且用这个 IP 打开"的请求。
- 手机打不开时：确认手机的 Tailscale 已连接；Mac 开了系统防火墙的话，在「系统设置 → 网络 → 防火墙 → 选项」里允许 Python 接收传入连接。
- 想用 Tailscale 的 HTTPS 域名（需要在 Tailscale 后台开启 HTTPS 证书）：改用 `agentchat install --https-only`，服务就只监听 `127.0.0.1`，再运行 `tailscale serve --bg --https=11443 http://127.0.0.1:18795`，地址见 `tailscale serve status`。

## 设置密码

**第一次打开网页时直接在页面上设置登录密码**（至少 8 位，输两遍），设完即登录。装好后请马上去设：设好之前，能打开这个地址的人都可以抢先设置。

- 只有还没有密码时页面才允许设置；已有密码后这个入口自动关闭。
- 忘记或想修改密码：在 Mac 的终端里运行 `agentchat passwd`（会让所有设备重新登录）。
- 只存加盐哈希；连续输错 5 次后会限速。

## 日常

- `agentchat start | stop | restart | status | logs`
- 数据在 `~/.agent-chat/`：密码哈希与登录状态 `auth.json`、会话昵称 `sessions.json`、日志 `server.log`、网页发的图片和文件 `uploads/`。
- 更新：`git pull` 后 `agentchat restart`。

## 行为

- 首页列出本机全部 tmux 会话（含不是网页建的）；Agent 类型按会话里实际运行的进程判断。
- 新建：Claude / Codex / CodeBuddy / Pi，或「Zsh」（在 `~` 开一个普通 Shell 会话，输入框里发的文字会作为 Shell 命令执行）。工作目录为 `~`，tmux 会话名取昵称（空格、点、冒号换成 `-`，重名会拒绝）。昵称留空时用小写 Agent 名称、`-` 和三个随机小写英文字母，例如 `codebuddy-bpd`，重名时自动重选。
  Claude、CodeBuddy 在 `~` 下启动时的"是否信任此目录"提示会自动选信任（否则第一条消息的回车会选中"退出"）：新建后盯 20 秒，发送消息时若提示还在，先选信任再发。
- Agent 的启动命令写在 `server.py` 的 `AGENTS` 里，用 `zsh -ic` 启动（会读你的 `~/.zshrc`）。你的机器需要别的启动方式（比如经 node 版本管理器启动，或想去掉免确认参数）时，不用改代码，在 `~/.agent-chat/agents.json` 里按 Agent 覆盖，然后 `agentchat restart`：

  ```json
  {"codex": {"command": "fnm exec --using=default codex --no-alt-screen"}}
  ```

  Claude 和 Codex 要保留"不用备用屏幕"的设置（`CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1`、`--no-alt-screen`），否则网页只能看到最后一屏；Codex 建议保留 `-c check_for_update_on_startup=false`，否则出新版时第一条消息的回车会触发自更新并退出。
  Pi 用 `pi --tui-mode regular` 启动以保留 tmux 历史，100 列下底部能完整显示模型和思考级别。`--approve` 用于信任项目配置和扩展，仅在想主动信任当前项目时使用。
- 输出每秒读一次 `tmux capture-pane`（纯文本，最近 3000 行）。为了在外面用手机流量、经 Tailscale 中继连回来时也快，打开一个还没看过的对话先只传最后 150 行、紧接着补全全部回滚；之后每秒只传和网页手里那份相比变了的部分（通常不到 1 KB）。回到看过的对话，没有未读蓝点就立即显示上次看到的内容，在后台查更新；有蓝点才等新内容到达再显示（连不上 Mac 时显示上次的内容，并提示连接中断）。没变化就不重画；响应都 gzip 压缩。看过的内容只留在这个网页的内存里，不写进浏览器存储。输入用带括号粘贴的 `paste-buffer` 再回车，多行消息不会被拆开。你发的消息显示为右侧气泡：Claude、Codex、CodeBuddy 认输入行的 ❯ / › / > 标记，消息里的空行、缩进行不会把它拆开，紧跟在下面的 Claude 折叠工具摘要（以「(ctrl+o to expand)」结尾的一行）不算你的消息；Pi 的消息没有标记，按它画的消息框认，并且要和该会话的 Pi 对话记录逐字对上（工具卡片的框一样，不会被认成你的消息），所以不是从网页新建的 Pi 会话只显示左侧气泡。Pi 底部的输入框和用量栏不放进对话，输入框里有草稿或开着选择菜单时照常显示。会话列表每张卡片下显示该会话里你最近发的一条消息（最多两行，斜杠命令不算）；Agent 答完这一轮、回到空闲后，改为显示它答复的开头，直到你发下一条。开头标着发送时间（到分钟；今天的只显示时分，更早的带日期）：你的消息取该 Agent 对话记录里这条消息的时间，答复取答完的时间；读不到记录时不显示，比如 Pi 第一轮还没写进记录时。是否答完、你有没有再发都读各 Agent 自己的对话记录，不看屏幕；你再发的消息失败或被打断时，仍显示你发的那条。手机上在对话页向右滑返回列表，横屏（包括语音全屏）时也一样。电脑上回车发送，Ctrl+回车（或 Cmd/Shift+回车）换行；手机上回车是换行，点「发送」发送。
- 首页和对话页都可点「− / +」调整阅读字号，会话列表和对话内容同步生效。同一浏览器刷新或重新打开后会保留设置。
- 同一会话同一时刻只处理一个写操作；每条消息带编号，断线重试不会重复发送。
- 发图片和文件：Agent 会话的输入框左边有回形针按钮（Shell 会话没有），可多选，任何类型的文件都行；选好的在输入框上方显示，图片是缩略图、其他文件显示文件名，点 ✕ 移除。点发送时先把它们传到这台 Mac（只有你能读）再发出消息：你写的文字（或按住说话转写的文字）后面每个一行「图片：路径」或「文件：路径」，没写文字时开头是「请看图片」（全是图片时）或「请看文件」。PNG、JPG、GIF、WebP 按文件内容认作图片，存为 `~/.agent-chat/uploads/日期/时分秒-随机.扩展名`，Agent 用自己的读文件或看图工具打开（Claude、Pi 用读文件，Codex、CodeBuddy 用看图工具），能不能看懂取决于当前模型是否支持图片；其他文件（包括 HEIC 照片）保留原文件名，存为 `时分秒-随机-原文件名`（字母、数字、`.`、`_`、`-` 以外的字符换成 `_`），Agent 用自己的工具读取。单个不超过 20 MB，空文件不收。超过 30 天的日期文件夹在下次上传时删除。你的气泡里只显示路径文字。
- 会话里跑的是 Shell 而不是 Agent 时，输入框发的文字直接敲进 Shell 并回车执行。切模型、切档位、新对话只对 Agent 会话可用。
- Claude、Codex 和 CodeBuddy 的网页 Model / Effort 走各自 CLI 菜单的会话内切换。CodeBuddy 的 Effort 会改全局默认（页面上有提示）。CodeBuddy 正在回答时不能切模型（它会打开菜单但不认回车），网页和 Telegram 会直接提示等这轮答完再切；所选档位当前模型不支持时如实报错，不显示已切换。在终端直接操作时，以 CLI 菜单标注的会话内与全局保存方式为准。
- 打开 Model 时，Codex 通过本机 App Server、Claude 通过 Agent SDK、CodeBuddy 通过本机 ACP 读取模型。读取失败可关闭菜单后重试。Codex 的 Effort 也自动读取，Claude 和 CodeBuddy 的 Effort 选项来自 `models.json`。
- Pi 的 Model 和 Effort 在网页弹窗里直接点选，选项和当前值来自该会话的原生菜单；取消会退出菜单。切换只对当前会话生效，不改默认值。有草稿或 Pi 正在工作时，不会把切换命令发进对话。
- GPT-6.3 Astra 在网页和 Telegram 使用 [OpenAI 的界面名称](https://learn.chatgpt.com/docs/models?surface=app)。Light 对应终端的 low，Extra High 对应 xhigh。Pi 的 openai-codex 接口把 minimal 和 low 都映射到 Light。Codex 支持时还可选择 Ultra 和 [Persistent](https://learn.chatgpt.com/docs/whats-new/gpt-63-astra)（持续处理长任务）。
- 「运行中 / 空闲」优先用 CLI 自己的记录：Claude 读会话登记文件 `~/.claude/sessions/<pid>.json` 的状态（等你确认或打开菜单时算空闲），Codex 读当前对话记录里这一轮的开始与完成/中断事件。读不到时（旧版本、CodeBuddy、Pi）看屏幕：Pi 看输入框边框上的转圈，CodeBuddy 和 Claude 看输入框上方带计时的状态行（下面挂着提示或待办也算），Codex 看「Working (时长 •」一行；窄窗格把「esc to interrupt」截掉也能认出。CodeBuddy 被打断时对话记录不写结束标记，所以不用它的记录判断。
- 未读蓝点只根据各 Agent 当前对话的完成记录显示；思考、工具输出、终端重绘和流式生成不会触发。打开对话后清除蓝点。识别不到该窗格的对话记录时不猜测。通过网页新建的 Pi 会话用 `pi-session-status.ts` 关联其记录。
- 对话顶部副行只显示模型和推理档位，从各自终端读取，终端里切换也会同步。Pi、Codex 和新版 CodeBuddy 读底部状态行；Claude 和已有 CodeBuddy 会话读欢迎区及切换确认，Claude 的会话切换确认优先于重绘的欢迎信息。Claude 历史不完整且缺少切换确认、或可读输出中缺少状态信息时留空，不把启动默认值或网页旧记录当作当前值。
- New：Claude、CodeBuddy 发 `/clear`，Codex、Pi 发 `/new`。输入框里有没发出的草稿时拒绝执行，避免命令被拼到草稿后面发出去。
- Pi 的「额度」在 New 旁。当前模型的提供方是 `openai-codex` 时，显示本机 Codex CLI 登录账号的剩余额度；不确认 Pi 与 Codex 是否登录同一账号。其他或未知提供方不查 Codex。
- 「按键」一排是方向键、Enter、Esc、Tab 等，用来操作 CLI 弹出的菜单。完整终端操作仍用终端。
- 宽度：所有 Agent 新建时都是 100 列。CLI 按窗格宽度自己断行，电脑窗口能整行显示；手机放不下时由网页把每行折成两行多，不会左右滚动，但表格、分隔线和代码会被折断。网页不提供改宽度的按钮：改窗格宽度时 Claude 不会重印之前的内容，每改一次，靠近底部的内容会在记录里多出一份（从几行到最后一整轮不等）。

## 可选：iPhone 主屏幕角标

用 iOS 16.4 或更新版本，在 Safari 打开 **Tailscale HTTPS** 地址并「添加到主屏幕」。从主屏幕图标打开并登录，点会话列表右上角的「···」→「主屏幕角标」，允许 **Agent Chat** 通知（Safari 本身的通知权限不通用）。如果之前是从 HTTP 地址添加的图标，请用 HTTPS 地址重新添加。

从开启后的新回复开始，角标数字是**有未读回复的会话数**。同一个会话答几次只算一个；打开会话看到回复后减一，全部看完就清零。锁屏或退出 App 后，Mac 上的 Agent Chat 仍会识别答完的回复，通过 Apple Web Push 更新角标。推送只显示「有新的 Agent 回复」，不含会话名和聊天内容。只想看角标，可以在 iPhone「设置 → 通知 → Agent Chat」（或添加时用的名称）保留「允许通知」与「标记」，关闭声音、横幅、锁屏及通知中心提醒。关闭角标或退出登录会停止本次登录的推送；保持登录到期后，重新登录并打开「主屏幕角标」即可。

Mac 上只需运行一次 `agentchat enable-push` 安装可选的 Web Push 依赖并重启 Agent Chat。发送密钥保存在 macOS 登录钥匙串，设备订阅加密保存在 `~/.agent-chat/`。不启用时，普通 HTTP/HTTPS 访问与网页未读蓝点不变；站点仍只在 Tailscale 内访问，不需要开放公网。Mac 需要能访问 Apple 的 `*.push.apple.com`。

## 可选：网页本地语音转写

**默认关闭，配置一般的电脑不用开。** 不配置时网页上不显示麦克风按钮，Mac 上也不运行、不下载任何模型，其他功能不受影响。本地识别模型要占不少内存和磁盘：例如 Qwen3-ASR 1.7B 的 MLX 8-bit 版约 2.3 GB；MLX 只能在 Apple 芯片（M 系列）的 Mac 上运行，Intel Mac 用不了。

麦克风在回形针按钮右边。点一下切换到「按住说话」；按住录音，正常松开即确认发送，可立即切换会话或返回列表。Mac 收齐录音后会在后台转写并发送到录音时的原会话，网页切到后台或关闭也不影响这一步；如果关闭网页时录音还没上传完整，就不会发送。网络不好、没等到 Mac 的回复时，录音留在网页里自动重试：每隔几秒问 Mac 这条有没有收到，已发出就显示「已发送」，还在转写就接着等，没收到才用同一个消息编号重新上传（Mac 按编号去重，不会打两遍），直到发出或点「取消」。重试期间别关网页，关了这段录音就没了。文字会显示在原会话的消息气泡里。还在按住时切走，或上滑后松开，都会取消录音。录音不限时长（网页单段录音最大 8 MB，约 17 分钟），长录音按约 2 分钟一段转写，转写时间随时长增加（8 分钟约 45 秒）。电脑上也可以聚焦「按住说话」按钮，按住空格或回车录音。首次授权麦克风后，如果已经松手，请再按住说话。点同一位置的键盘按钮切回文字，原有草稿不会被语音带走。输入框上方待发的图片和文件会跟这条语音一起发出：松开后先把它们传到 Mac，Mac 在转写出的文字后面每个加一行「图片：路径」或「文件：路径」；语音没发出去（转写失败等）时它们留在原处，下一条消息照样带上。若已转写但遇到 Agent 菜单等阻挡，可回原会话重试发送文字。仅运行中的 Agent 会话支持，Shell 不支持。

手机或平板横屏时，语音模式会全屏：顶栏、按键和输入框都收起，屏幕最左边留出一条不放文字的按钮栏：上端是语音球，下端是字体「+」「−」；横屏时刘海在侧边中间，按钮在上下两端，手机往哪边转都不会被挡。其余地方铺满聊天内容；录音状态浮在语音球右边，不会把内容往上顶。按住语音球不动约 0.3 秒开始录音，松开发送；要取消就按着往下滑一大段（约 120 像素，比竖屏「按住说话」的上滑取消长一倍，手指稍微挪动不会误取消），看到语音球变红再松开；轻点一下退出全屏，回到文字输入（只是轻点不会打开麦克风，录音转写发送期间也能点）。在内容上向右滑回到会话列表。竖过来时回到普通的「按住说话」，再横过来又进入全屏。电脑上不会全屏。

同一浏览器或主屏幕 App 会记住你选的语音或文字模式。发完语音、返回列表、切换会话或重新打开，都不会改掉你的选择。Shell 等不支持录音的会话仍显示文字输入，不会覆盖这个设置。

需要支持 `MediaRecorder` 的浏览器及安全上下文，手机请走 Tailscale HTTPS，普通 Tailscale IP 的 HTTP 页不能录音。开发测试可用本机 `localhost`。不启用时照常打字、发图或使用系统键盘听写。

Mac 管理者可在 `~/.agent-chat/transcription.json` 配置本地、非联网的识别命令，例如让安装好的 Qwen MLX 转写程序使用自己的模型和词表：

```json
{
  "ffmpeg": "/opt/homebrew/bin/ffmpeg",
  "command": [
    "/absolute/path/to/venv/bin/python", "/absolute/path/to/transcribe.py",
    "--backend", "qwen", "--model-dir", "/absolute/path/to/qwen-model",
    "--prompt-file", "/absolute/path/to/qwen-prompt.txt", "--ffmpeg", "/opt/homebrew/bin/ffmpeg"
  ]
}
```

配置中的程序路径必须是绝对路径。服务端先解码录音为本地 WAV，将 WAV 文件路径作为命令最后一个参数，不经过 shell；命令在标准输出返回 UTF-8 转写文字，空输出代表没听到语音。仅接受 MP4 音频、WebM 和 Ogg（Telegram 语音条），单段最多 8 MiB，同一时间处理一条。临时录音处理后清理，不保存为聊天附件；只有转好的文字发送给 Agent。移走配置文件并刷新网页即可停用，不影响其他功能。

## 可选：Telegram

在 Telegram 里和同一批会话对话：一个专用机器人，跟它的私聊里**一个话题就是一个 tmux 会话**。网页照常可用，两边操作的是同一个会话（同一把会话锁，不会把按键交错敲进去）。

**只连 Agent，不连 Shell**：话题里的文字只会发给 Claude、Codex、CodeBuddy 或 Pi。每次发送前都核对这个会话还是绑定时那一个（名字和创建时间），并且前台确实是那个 Agent；Agent 退出、会话被关掉或换成同名新会话时，话题提示「会话已结束」，之后的消息一律不发。内容会经过 Telegram 的服务器；谁拿到你的 Telegram 账号就能指挥这台 Mac 上的 Agent，请给 Telegram 开两步验证。

**设置**

1. 在 @BotFather 新建机器人（/newbot），并在机器人设置里打开 **Threaded Mode**（私聊话题）。给它发一次 /start。
2. 写 `~/.agent-chat/telegram.json`（只放这台 Mac 上，权限 600）：
   ```json
   {"allowed_user_id": 123456789, "proxy": "http://127.0.0.1:1082"}
   ```
   `allowed_user_id` 是你自己的 Telegram 数字 ID，只有这个账号的私聊会被处理，群组、频道、别人发来的一律丢弃。`proxy` 可省略；本机连 Telegram 要走代理时填 HTTP 代理地址。
3. 运行 `agentchat telegram-token`，按提示粘贴机器人令牌：令牌存进登录钥匙串（服务名 `agent-chat-telegram`），不写文件；保存后自动重启服务。

`agentchat status` 会多一行 Telegram：最后一次收、发成功的时间，连续失败的次数和最后的错误类别。停用：删掉 `telegram.json`（或钥匙串里的令牌）再 `agentchat restart`。

**用法**

- `/new [昵称]` 选一个 Agent 新建会话；`/sessions` 列出正在运行的 Agent 会话（网页、终端里开的都算，Shell 不列），点按钮接到 TG。在还没连会话的话题里发，就用这个话题（标题改成「Agent · 昵称」）；在已连着会话的话题里发，另建一个话题。打开 Threaded Mode 后，Telegram 会把在机器人聊天里直接发的每条消息放进一个新话题，所以直接发 /new 或直接说话都行：直接说话会先问用哪个 Agent，建好后把刚才的话发过去。
- 网页或终端里新建的 Agent 会话（这项功能开启之后建的，Shell 不算）会在 15 秒内自动在 TG 开一个话题；你删掉或关掉的话题不会再自动建。推到 TG 的答复在 iPhone 主屏幕角标上算已读（TG 推送早于角标推送时；偶尔晚了，下次推送或打开网页时更正）。
- 话题里直接发文字、语音、图片、文件。连续发的几条（安静 1.2 秒后，最多 10 条）合成一条发给 Agent，格式和网页一样：先是文字，再每个附件一行「图片：路径」「文件：路径」，文件存进网页上传用的同一个目录。语音条用上面的本地转写（不限时长，Telegram 机器人只能下载 20 MB 以内的文件），转出的文字回显在话题里再发出，超过一条消息的长度就分几条。回复或引用某条消息时，被引用的原文（最多 1500 字）放在你的话前面。发出后你的消息上会出现 👀。
- Agent 运行时话题里有一条「⏳ 运行中」，每 15 秒更新耗时，带一个「看屏幕」按钮（同 /screen）；答完时这条删掉，发出本轮的最终答复全文（读各 Agent 的对话记录，不读屏幕）。标题、代码块、链接按 Telegram 格式显示，表格改成每行一组；超过一条消息的长度就按段落拆开，超过三条时只发前三条，再附整篇 .md 文件。网页或终端里发起的那一轮，答复同样发到话题。
- Agent 停在选择菜单（Claude 的提问、确认等）时，话题里会出现屏幕底部的菜单和数字、方向、空格、回车、Esc 按钮，点按钮就是在终端里按那个键。Claude、CodeBuddy 的输入框还在屏幕底部时不算菜单：Claude 额度用完、等自动继续时，输入框下面那行「Esc to cancel」只是状态，不出按钮，消息也照常发。CodeBuddy 的菜单不认数字键，只给方向和回车：用 ↓ 移到选项、回车选中，再回车提交。
- 话题里的命令：`/cancel` 按 Esc 打断；`/clear` 开新对话；`/screen` 看终端最后 40 行；`/model`、`/effort` 用按钮切模型和档位（和网页一样只改本会话，CodeBuddy 的档位除外）；`/usage` 看剩余额度（和网页的额度页同一来源：话题里看这个 Agent 的，Pi 用 Codex 提供方时看 Codex 的，CodeBuddy 没有；话题外看 Claude 和 Codex 两个）；`/close` 确认后关掉这个会话并删掉这个话题（删不掉时标题前加 ✖，可手动删）。在网页或终端里关掉会话（tmux 会话没了）时话题同样删掉；只是 Agent 退出、tmux 还在时，话题保留并提示「会话已结束」。删话题本身不会关 tmux：会话照常运行，之后可用 /sessions 接回来。
- Agent 发文件给你：话题里发出的第一条消息前会带一行说明，告诉 Agent 在答复里单独写一行 `[[send-file: 绝对路径 | 说明]]`，机器人就把那个文件发到话题（代码块里的不算；每轮最多 10 个、单个 50 MB）。`.env`、私钥、证书、`~/.ssh`、钥匙串、各 CLI 的登录凭据和 `~/.agent-chat` 等会被拦下，只回一句「没发送」。这是防误发，不是沙箱。
- 收到的消息位置在处理前就存盘，还没处理完的聊天消息（文字、语音、图片、文件）连同内容另存一份：服务重启或崩溃后，没开始发给 Agent 的自动补发（语音重新转写），正在敲进 Agent 的那条不重发，改为提示你看一眼会话、没收到再重发，所以不会把同一条敲给 Agent 两次。斜杠命令和按钮不补。重启后不重复发已发过的答复，期间答完的（24 小时内）补发。日志只记方法名、状态码和错误类别，不记令牌、消息内容、转写文字或文件路径。

## 没做的

- 不渲染 ANSI 颜色、不做逐字流式；不做完整终端。
- 网页新建的会话在没有终端连接时宽 100 列；终端连上后会变成终端的宽度，断开后保持那个宽度，属正常。
