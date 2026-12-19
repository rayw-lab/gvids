# gvids

[English](README.md)

<p align="center"><img src="docs/img/oil-rig-sample.jpg" width="720"
  alt="钻井平台样片截帧：上排中文版，下排英文版"></p>

<p align="center"><a href="examples/oil-rig/film.yaml"><code>examples/oil-rig/film.yaml</code></a> 做出的 31 秒样片：
<a href="https://github.com/rayw-lab/gvids/releases/download/v0.1.0/oil-rig-zh.mp4">中文版</a> ·
<a href="https://github.com/rayw-lab/gvids/releases/download/v0.1.0/oil-rig-en.mp4">英文版</a>。
英文版沿用同一条视频和配乐，只重出了旁白和字。</p>

**在终端里，或者让你的编程 Agent，用 Google Vids 做讲解短片。** 一份 yaml 出一条带旁白、配乐、标题和标签的竖屏片：几段视频一镜到底接续下去，旁白用 Gemini，配乐用 Lyria，最后在本机用 ffmpeg 合成。花额度之前先报价，每一笔扣费都记账，中途断了重跑会从断点接上，不会重复扣。

```bash
uv tool install gvids-cli
gvids auth login          # 在弹出的 Chrome 窗口里登录你的 Google 账号
gvids doctor              # 检查 Python、Chrome、ffmpeg、中文字体和登录状态
gvids narrate "你好，这是我的第一条旁白。" -o hello.wav   # Pro 和 Ultra 的旁白不扣额度
```

需要 **Google AI Pro 或 Ultra** 账号，以及 macOS、Google Chrome 和 ffmpeg。要做整条片，把本仓 clone 下来，从样例开始：`gvids film plan examples/oil-rig/film.yaml`（只报价，不花额度）。

实测：从空的 venv、空的数据目录开始，到听到第一条旁白，一共 **3 分 51 秒**，其中登录占了 3 分 23 秒。测试用的账号之前已经同意过 Vids 条款，全新账号会多一个「同意」框。登录好之后桌面右上角会弹一条通知，60 秒后 Chrome 窗口自己关掉，`gvids auth login` 接着往下走。这一分钟留给新账号点「同意」；想早点继续，关掉窗口或在终端按回车就行，等多久可以用 `--close-after` 改。（3 分 51 秒是 0.1.0 测的，那一版要你自己关窗口。）

## 能做什么

| | |
|---|---|
| 一份文件出整条片 | `gvids film plan / make / sheet / compose film.yaml`：首帧、接续链、旁白逐句切开、配乐拉到片长、标题和标签，母版 −15 LUFS。 |
| 视频片段 | `gvids omni t2v`（文字，或用 `-i` 给 1 到 3 张参考图）、`omni extend`（一镜到底接着拍）、`omni edit`（用提示词改片）。 |
| 旁白和配乐 | `gvids narrate`（Gemini TTS，Pro 和 Ultra 不扣额度）、`gvids music`（30 秒片段，或加 `--song` 出整曲）。 |
| 口播头像 | `gvids avatar "你好，今天讲……"`：预设角色，对口型。**台词可以是中文。** |
| Flow 首帧、音效 | 在 version 2 的 `film.yaml` 里：`key_image.source: gflow` 用 Google Flow 的免费 `nano3` 出首帧（要装 [gflow-cli](https://pypi.org/project/gflow-cli/) 0.119.0 或更新的版本并登录），`sfx:` 从 Openverse 取 CC0 / CC BY 音效，署名写进 `film.CREDITS.md`。例子：[`examples/oil-rig-gflow`](examples/oil-rig-gflow/film.yaml)。 |
| 生图 | `gvids image --aspect 9:16`。 |
| 批量 | `gvids batch list.jsonl --dry-run` 先报整单的价，`--yes` 开跑，可以断点续跑。 |
| 本机合成 | `gvids compose timeline.json`：不扣额度，也不连 Google。 |

## 为 Agent 设计

- 每个命令都支持 `--json`：标准输出只有一个 JSON 对象，带 `schema_version`。失败时给出错误码 `error`、`exit_code`、`charged`（`no` / `yes` / `unknown`），以及一句转告用户的 `next_action`。
- 花额度必须带 `--yes`。在 `--json` 模式下不带它，命令会以 exit 2 `spend.unconfirmed` 返回预算，什么都不发，所以 Agent 必须先问用户。
- 结果未知（exit 61）时绝不自动重发：台账会扣住这份输入，直到 `gvids jobs fetch` 或 `jobs resolve` 结清。
- 请求被拒后，这个号进入冷却（先 30 分钟，再被拒冷却 6 小时）；每次启动之间有间隔，每小时有上限。
- 这些规矩写在 [`AGENTS.md`](AGENTS.md)（Codex 等）和 [`skills/gvids/SKILL.md`](skills/gvids/SKILL.md)（Claude Code）里。

## 和同类工具比较

截至 2026 年 12 月，信息取自各项目自己的 README：

| | gvids | [vids-mcp](https://github.com/GTAI-1/vids-mcp) | [gflow-cli](https://github.com/ffroliva/gflow-cli) |
|---|---|---|---|
| 对应的 Google 产品 | Vids | Vids | Flow（Veo、Imagen） |
| 使用方式 | 带 `--json` 的命令行，加 Agent 技能 | MCP 服务 | 命令行、MCP |
| 怎么驱动服务 | 在 Chrome 里读 Vids 编辑器，每次生成作为一条记账的请求发出 | 在一个一直开着的 Chrome 窗口里点编辑器的按钮 | Flow 的请求，加 Flow 网页 |
| 一份文件出整条片 | 支持（`film.yaml`） | 靠对话 | 不支持 |
| 花额度之前 | 先报价，要 `--yes` | 在对话里问 | 要 `--yes` |

## 安装和第一次使用

```bash
brew install ffmpeg                 # 没装的话
uv tool install gvids-cli           # 或者：pipx install gvids-cli
gvids auth login                    # 你自己登录；gvids 只负责打开窗口、等你登完
gvids doctor                        # 检查 Python、Chrome、ffmpeg、中文字体和登录状态
gvids narrate "你好，这是 gvids。" -o hello.wav    # Pro 和 Ultra 不扣额度
```

然后做一条片。样例在本仓里，装好的包里没有，所以先 clone：`git clone https://github.com/rayw-lab/gvids && cd gvids`。把 `examples/oil-rig/film.yaml` 复制成 `film.yaml`，先跑 `gvids film plan film.yaml` 看要花多少（1 张图、30 秒视频、1 条配乐），再照 [`examples/README.md`](examples/README.md) 往下走。各字段的说明见 [`docs/film-yaml.md`](docs/film-yaml.md)。

数据（登录资料、台账、下载的文件）放在 `~/Library/Application Support/gvids`，设 `GVIDS_HOME` 可以换位置。`gvids.db` 是扣费记录，请保留。

## 常见问题

**免费的 Google 账号能用吗？** 没有测过。Google 帮助页写的免费额度更少（每月 60 秒视频、6 条头像视频、旁白按次扣点、没有音乐）。gvids 只在 Pro 和 Ultra 上测过。

**它会自己花我的额度吗？** 不会。每个花额度的命令都要 `--yes`，或者你在交互里确认；`film plan` 和 `batch --dry-run` 会先报价。

**角落里那个 ✦ 是什么？** Vids 给生成内容加的标记，gvids 保留它。

**出问题了。** 先跑 `gvids doctor`，再附上 `gvids doctor --bundle report.zip` 开 issue。这个包里只有版本、检查结果和错误码，不含路径、提示词、邮箱或链接。

## 许可

MIT。号锁和文件校验的部分代码来自 gflow-cli（MIT），见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。gvids 与 Google 没有关联。
