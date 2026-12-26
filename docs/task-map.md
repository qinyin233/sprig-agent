# 按当前任务选取代码地图

在 TUI 里输入 `/map --task 修复 Service.get 对空响应的处理`，按 Enter 查看本地地图。它只显示位置，不会向模型发请求或附加到对话。想精确筛选名称或文件路径时用 `/map Service.get`。直接输入 `/map` 仍按原来的方式列项目。

模型调用 `project_map` 而未指定 `query` 时，Sprig 取当前未摘要区段中最后一条用户请求作为排序依据。运行中用 Enter 改方向后，下一次地图按新要求排序。应用通知、工具输出和计划不能替代这条要求。[只读调查](exploration.md)使用单独批准的调查描述和目录。没有可用任务时保持普通地图。

## 首轮地图

默认情况下模型需要先提出一次 `project_map` 调用。想让模型在收到任务时直接看到相关位置，可以在个人 `config.toml` 的已有 `[context]` 表里添加一行。

```toml
[context]
task_map_bytes = 2048
```

启动时使用 `--task-map-bytes 2048` 也可以。该值包含附加消息和协议开销，允许 512 到 16384。设为 0 关闭。启用后，模型提供商会收到部分工作区相对路径、声明名和行号。显式项目配置不能设置此值。只想在本地查看时，保留默认值并用 `/map --task`。

在 TUI 按 Enter 发出新任务或中途引导后，Sprig 在真实请求之前附加一条标注为不可信数据的临时地图。下一轮不会自动重发。新引导使用新的筛选条件。响应出错后的恢复、单纯继续旧任务或正在运行的后台作业都不会触发额外地图。附加消息不写入会话。模型如在后续回复中提及这些位置，回复仍按正常会话规则保存。

筛选使用明确提及的声明、所在类型或文件，也会保留名称中至少有两个词与任务重合、且其中至少一个来自代码标识符的声明。比如要求参照 `MissingSection` 处理 pages 时，可以匹配到 `MissingPage`。没有匹配或空间不足就省略。输出始终表示局部索引，不能据此断定仓库里没有某项实现。

地图沿用工作区、忽略规则、敏感内容过滤和扫描上限。任何一个 `project_map`、`list_files` 或 `read_file` 不可用时，自动扫描关闭。已有工具、文件、规则、验收反馈和历史优先占用请求空间。地图没有源码正文或 `read_id`，看过位置后仍须读取内容、核对版本并逐次批准写入。

### 首轮离线对照

在 Windows 上以固定任务文本和原始工作区运行下列脚本。用 `messages` 和 `responses` 替换协议名重复测试。每次只记录一次完整的模型请求，客户端返回固定文本，没有调用工具。每个协议、仓库和预算各测一次冷启动和一次相同任务复用索引，要求两次地图一致，结束后核对夹具字节。

```powershell
uv run --locked python -I -B scripts/benchmark-task-map.py --click ./click-pinned --requests ./requests-pinned --protocol chat_completions --first-request
```

| 地图上限 | Click 首次可见的预选声明 | Requests 首次可见的预选声明 |
| --- | --- | --- |
| 512 字节 | `UsageError` | `JSONDecodeError` |
| 1024 字节 | 上一项和 `Group.resolve_command` | `JSONDecodeError` |
| 2048、4096、8192 或 16384 字节 | 上两项和 `NoSuchOption` | `JSONDecodeError` |

两个仓库、三个协议、六档预算的 36 组固定输入中，最大请求为 15746 字节，低于 16384 字节上限。表格按协议合并了相同的观察。该对照只测第一轮位置可见性，不能代表模型会选对修改、通过测试或节约相同的调用费用。

## 什么时候会省略声明

如果完整地图能放进工具输出和下一次请求，就按原路径顺序返回。如果放不下，Sprig 会标出 `truncated=true` 和 `ranked_by="task_and_syntactic_calls"`。每个只显示部分声明的文件还会带 `symbols_truncated=true`。连提示都放不下时，可能只有空地图和截断标记，或返回预算错误。

1. 按现有文件访问策略扫描。完整文件上限 512 KiB，目录扫描上限为 5000 个条目和 8 MiB。文件不因排序获得读取权限。含已配置凭据的文件不进入任务索引。返回之前复核隐私规则。
2. 任务超过 8192 个字符时各取首尾 4096 个字符用于匹配。优先识别限定名、复合标识符和具体文件名。下划线和大小写边界能帮助匹配相关的声明。排序不需要额外的模型请求。
3. 最多对 8192 个候选做最终排序。空间不足时先按任务匹配度和位置缩小候选范围。调用分析按路径顺序最多考察 256 个已解析的文件，累计最多 2 MiB。每个其他文件中对同一个简单名称的语法调用最多贡献一次，同名声明越多，这条线索的权重越低。重载项先保留一个位置，再按剩余空间补充。
4. 排序后仍受实际 JSON 编码和协议请求预算约束。源码只在这次扫描中使用，跨请求的解析缓存只存有界元数据。即使上次命中缓存，这次仍检查文件和内容版本。

这些调用位置仅按语言和名称匹配，可能遗漏别名、跨语言调用和动态分派，也可能混入同名方法。一般地图不返回源码和 `read_id`。例如从地图得知 `Service.get` 在 `src/service.py` 后，可用 `read_file(path="src/service.py", symbol="Service.get")` 核对正文，或用[带源码的调用查询](call-sites.md)检查用法。修改仍需当前版本和新的批准。

## 实现参考

阅读了 [Aider 的声明和引用加权](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/repomap.py#L465-L558)和[按长度选择地图](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/repomap.py#L648-L701)。Aider 在文件图上使用 PageRank。Sprig 复用本地解析器，按任务匹配和不同调用文件数直接排序。没有新增依赖。

OpenCode 的[搜索结果渲染](https://github.com/anomalyco/opencode/blob/48471e4970c477bcf9774dc006764efb05b7bf47/packages/core/src/tool/plugin/grep.ts#L46-L80)给截断提示预留空间，[文件读取](https://github.com/anomalyco/opencode/blob/48471e4970c477bcf9774dc006764efb05b7bf47/packages/core/src/tool/plugin/read.ts#L390-L433)保留续读位置。这里的地图保留完整声明和行号，便于下一步定向读取。以上只对照源码，没有对其他客户端测速。

## 两个固定仓库的可见性对照

2026-12-26 在原生 Windows、Python 3.13.0 上复测。对比 [10ff5b8](https://github.com/qinyin233/sprig-agent/commit/10ff5b83717603e8a2b595a43f91570c96151524) 和本次修改。各自使用基准加载器验证的原始任务和工作区，[Click](repository-task-benchmark.md) 有 52 个文件，[Requests](requests-task-benchmark.md) 有 40 个文件。只用初始快照，未加载参考补丁。

固定回复先调用 `project_map({})`，再结束。每个仓库组合了 Chat Completions、Messages、Responses 和 256、512、1024、2048、4096、8192、16384 字节七种工具输出上限。请求上限固定为 16384 字节。每组分别用空缓存和同一工具实例的热缓存运行一次，核对两次的地图内容一致。下表统计第二次模型请求里能看到正确路径及声明名的组合数，重复运行不重复计数。

| 仓库 | 目标声明 | 旧版 | 本次 |
| --- | --- | ---: | ---: |
| Click | 任务提到的 `UsageError` | 3/21 | 21/21 |
| Requests | 任务提到的 `JSONDecodeError` | 0/21 | 21/21 |
| Click | 相关实现 `Group.resolve_command` | 0/21 | 9/21 |
| Click | 类似异常 `NoSuchOption` | 3/21 | 9/21 |

两个相关实现都在工具预算至少 4096 字节时可见。新版第二次请求最大为 16381 字节。代价是首次扫描更多代码。下表为一次本地运行中 21 组的中位毫秒数，包含固定回复和请求准备，受磁盘与处理器负载影响。

| 仓库 | 旧版首次 / 重复 | 本次首次 / 重复 |
| --- | ---: | ---: |
| Click | 57 / 14 | 285 / 61 |
| Requests | 21 / 10 | 131 / 35 |

复测使用相同的[脚本](../scripts/benchmark-task-map.py)。旧版需把该脚本放进旧版源码的 `scripts` 目录。按两个仓库的基准说明准备好私有夹具，再运行以下命令。可将协议改为 `messages` 或 `responses`。

```sh
uv run --locked python -I -B scripts/benchmark-task-map.py --click ./click-pinned --requests ./requests-pinned --protocol chat_completions
```

这是固定调用的可见性实验。没有联系远程模型、执行修复或重跑 642 项验收，不能据此估算模型完成任务的概率。协议回环、批准、引导和隐私回归可用 `uv run --locked python -m unittest tests.test_task_map -v` 复测。
