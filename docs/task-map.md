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

## 按名称附上源码

已知道目标函数时，模型常常先请求读文件，下一轮才开始回答。启动时加 `--task-source-bytes 4096`，或在个人配置的已有 `[context]` 表中设置 `task_source_bytes = 4096`。例如发送“解释 Library.fetch 遇到空输入时的行为”，首轮就可以得到该函数的完整编号源码。开启此项会向当前模型提供商发送工作区代码。它和只发送位置的 `task_map_bytes` 各自默认关闭，也可一起使用。

| 写法 | 筛选方式 |
| --- | --- |
| `Library.fetch`、`Library::fetch` | 逐段核对声明名，支持文件路径对应的模块前缀 |
| `parse_input`、`UsageError` | 下划线或内部大写的代码名可直接写在任务里 |
| <code>&#96;fetch&#96;</code> | 普通单词和非 ASCII 名称用反引号点名 |

匹配区分大小写。同一个名字在本次局部扫描中匹配到多处就略过，可以换成限定名。仅凭部分单词或调用次数不会附上代码。长请求只看开头和结尾各 4096 个字符。最多记录 32 个候选名称，复核其中最多 8 处，按用户提及顺序附上最多 4 个完整声明。局部扫描不保证覆盖全部工作区。

每次新增额度为 1024–16384 字节，包含必要的目录规则和协议开销。已有历史、工具定义和任务地图优先占用空间。超出请求额度、会话额度、压缩阈值或工具输出限制时可省略部分或全部声明。需要 `project_map`、`list_files` 和 `read_file` 均可用。文件须通过路径、全文件敏感内容及版本检查。请用工作区根目录的 `.sprigignore` 排除私有文件。`.gitignore` 只管理 Git 跟踪。

源码仅随新任务或新引导的首次请求发送，作为不可信数据放在用户要求之前。会话不保存这条临时消息。模型回复、工具调用和差异中引用的内容仍按原规则处理。允许按行编辑时可以使用随附的 `read_id`，文件变化后必须重读，每次写入仍须批准。只读模式不签发这些标识。想持续附带一个文件时请使用[文件引用](text-transfer.md)。

在固定 Click 和 Requests 输入上，可用下列离线命令分别测三个协议，把 `chat_completions` 换成 `messages` 或 `responses` 即可。

```powershell
uv run --locked python -I -B scripts/benchmark-task-map.py --click ./click-pinned --requests ./requests-pinned --protocol chat_completions --first-source
```

本次在 Windows 上测了每个仓库、协议、额度组合的首次和重复请求，模型客户端只返回固定文本。三种协议结果一致。Click 在 1024 和 2048 字节时省略了 `UsageError`，在 4096、8192、16384 字节时带上了完整声明。Requests 在上述五档都带上了 `JSONDecodeError`。该检查只衡量首轮可见性与请求大小。

## 什么时候会省略声明

如果完整地图能放进工具输出和下一次请求，就按原路径顺序返回。如果放不下，Sprig 会标出 `truncated=true` 和 `ranked_by="task_and_syntactic_calls"`。每个只显示部分声明的文件还会带 `symbols_truncated=true`。连提示都放不下时，可能只有空地图和截断标记，或返回预算错误。

1. 按现有文件访问策略扫描。完整文件上限 512 KiB，目录扫描上限为 5000 个条目和 8 MiB。文件不因排序获得读取权限。含已配置凭据的文件不进入任务索引。返回之前复核隐私规则。
2. 任务超过 8192 个字符时各取首尾 4096 个字符用于匹配。优先识别限定名、复合标识符和具体文件名。下划线和大小写边界能帮助匹配相关的声明。排序不需要额外的模型请求。
3. 最多对 8192 个候选做最终排序。空间不足时先按任务匹配度和位置缩小候选范围。调用分析按路径顺序最多考察 256 个已解析的文件，累计最多 2 MiB。每个其他文件中对同一个简单名称的语法调用最多贡献一次，同名声明越多，这条线索的权重越低。重载项先保留一个位置，再按剩余空间补充。
4. 排序后仍受实际 JSON 编码和协议请求预算约束。源码只在这次扫描中使用，跨请求的解析缓存只存有界元数据。即使上次命中缓存，这次仍检查文件和内容版本。

一般地图不返回源码和 `read_id`。例如从地图得知 `Service.get` 在 `src/service.py` 后，可用 `read_file(path="src/service.py", symbol="Service.get")` 核对正文，或用[带源码的调用查询](call-sites.md)检查用法。修改仍需当前版本和新的批准。

## JS 和 TS 怎样区分同名实现

假设 `legacy.ts` 和 `current.ts` 都定义了 `parseEntry`。下列代码把实际调用和声明隔开了两层。

```ts
// api/index.ts
export {parseEntry as read} from "../current.js"

// app.tsx
import {read as load} from "./api"
load(input)
```

运行 `/map --task 修复 app.tsx 使用的 parseEntry`。需要排序时，Sprig 把相同任务相关度的 `current.ts` 排到 `legacy.ts` 前。代码地图也识别具名导入、默认导出、命名空间调用、`new` 和 JSX 组件引用。显式指定 `legacy.parseEntry` 的优先级更高。完整地图和带 `query` 的查询独立于此排序。

Sprig 只在本次获准扫描的文件中查找匹配的导出，不读取额外路径或加载项目。可以匹配显式后缀、省略后缀和目录入口 `index`。源文件 `.ts`、`.tsx`、`.mts` 和 `.cts` 也能匹配相应的编译输出后缀。如果同时看到 `current.js` 和 `current.ts`，该导入无法唯一确定实现，就沿用普通排序。

这里使用语法线索。每个文件最多处理 256 个导入与导出名、128 个调用目标，最多追踪四次具名转导出。目录层级、名称长度和索引总量另有上限。纯类型导入、局部遮蔽、动态路径、星号转导出、包名和 CommonJS `require` 不提供这些排序线索。未解析 tsconfig、构建别名或运行时绑定。缓存保存相对模块名的摘要与有限的标识符，重新查询按当前文件路径和可见范围重新匹配。组件线索只参与排名。

### 2026-12-27 复验

[固定回复脚本](../scripts/benchmark-import-links.py)在六个同名模块中轮换目标，包含直接、别名、命名空间导入、具名转导出、跨一个中间模块调用以及 JS 和 TSX 的组件。三协议各测首轮地图 512 字节、工具结果 256 字节两种入口。冷查询和重复查询的结果与请求大小一致才记一次。下表的分数代表目标排第一的组合数。[原始计数与源码摘要](benchmarks/script-links-20261227.json)

| 文件 | 原排序 | 加入导入线索 |
| --- | ---: | ---: |
| JavaScript | 36/72 | 72/72 |
| TypeScript | 30/60 | 60/60 |
| TSX | 36/72 | 72/72 |
| Python 回归 | 48/48 | 48/48 |

复验示例为 `uv run --locked python -I -B scripts/benchmark-import-links.py --language tsx --protocol messages`。更换语言和协议可复查其他组合。测试使用本地固定响应，只衡量代码位置能否进入有限上下文。

## 两个 Python 文件都有同名函数时

假设 `alpha.py` 和 `omega.py` 都定义了 `parse_entry`，`jobs.py` 里有以下代码。

```python
from .omega import parse_entry as load

load(data)
```

执行 `/map --task 修复 jobs.py 使用的 parse_entry`。当原地图需要排序且两个定义对任务文本的匹配得分相同时，Sprig 会优先展示 `omega.py`。用户明确指名的 `alpha.parse_entry` 仍然优先。首轮附加的任务地图也采用该规则。普通的完整地图和显式 `query` 查询保持原样。

Sprig 会在已有的语法扫描里记录顶层导入与调用，再用本次可访问的文件解析模块名。排序先看任务提到的文件或唯一匹配的复合标识符所在文件是否直接调用目标，再看是否通过一个中间模块调用，最后比较不同调用文件数。同一文件多次调用或使用多个别名只算一次。参考了 [Aider 的仓库地图说明](https://aider.chat/docs/repomap.html)和[文件引用排序源码](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/repomap.py#L365-L548)。Sprig 只在文本条件相同的同名模块级声明之间交换顺序。

解析只尝试工作区根目录、`src/` 布局和相对导入。每个文件最多处理 128 个顶层导入名和 128 条调用关系。遇到星号导入、重名模块、别名被遮盖或超过限制时，受影响的线索会被舍弃。不加载包，不执行项目代码，不额外扫描磁盘。语法调用不保证运行时绑定，动态导入、条件分支、属性分派、跨语言调用或特殊包布局仍可能误判。缓存只增加有界的导入和调用标识，每次重新按当前的路径与任务解析关系。

### 2026-12-27 回放

[复现脚本](../scripts/benchmark-import-links.py)在六个模块放置同名函数，轮换靠前与靠后的真实目标，覆盖直接导入、相对导入、模块别名和一个中间模块。用三种协议分别测试 512 字节的首轮附加和 256 字节的工具结果。正确文件排第一的组合从 24/48 增至 48/48。每组再次查询核对结果一致，不重复计分。脚本使用固定回复，不衡量模型选取文件或修复成功率。

```sh
uv run --locked python -I -B scripts/benchmark-import-links.py --protocol chat_completions
```

另用下节的三个固定仓库重复测量。每份输入、每个协议和每种入口各自比较，18 组的地图摘要和请求字节数全部保持一致，热缓存的额外 Python 解析次数均为零。下表是 Windows 上三种协议的中位数，单位为毫秒，按改动前 → 改动后展示。每种入口有三次冷查询和六次重复查询，同机正在跑其他测试，时间波动不能用于推断总体加速。[原始计数、耗时和摘要](benchmarks/imported-calls-20261227.json)

| 输入 | 首轮附加冷查询 | 首轮附加重复 | 工具冷查询 | 工具重复 | 缓存字节 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Click | 407 → 348 | 74.5 → 60.5 | 397 → 346 | 111 → 102.5 | 125251 → 135419 |
| Requests | 192 → 180 | 39.5 → 47 | 189 → 184 | 62.5 → 68 | 65009 → 73861 |
| Sprig | 1094 → 1080 | 146 → 148.5 | 1071 → 1087 | 192.5 → 215 | 182797 → 216132 |

## 连续查询大仓库

同一进程中多次查询时，调用名称与声明现在共用文件内容摘要对应的缓存项。此前用 121 个不同的模块填满 128 项缓存后，第二次遍历收集调用名又会淘汰大部分声明。现在补充调用名的空间不足时，仍返回本轮结果，只放弃这次补充缓存。缓存上限仍为 128 项、1 MiB 编码元数据。源码和语法树仅用于本次扫描。查询前仍读文件、验证访问规则和内容，修改时间相同也会识别字节变化。

当已确定需要排序时，后续的 Python 模块按路径顺序处理。同一棵树可用于提取声明和调用名，处理完一个文件就释放。语法损坏的文件不占已解析文件名额。需要调用位置或声明全文时，仍另行获取相应索引并复核内容。

### 2026-12-26 离线对照

Windows、Python 3.13，分别在三个协议下运行首轮附加和模型调用地图两种流程。每个组合都建立全新缓存，依次测首轮及两次重复请求。下表每个首轮数值取 3 次中位数，重复请求取 6 次中位数，箭头左侧为旧实现。18 组共 54 对请求的地图 JSON 摘要和请求字节数一致。[完整数字与源码摘要](benchmarks/ranked-cache-20261226.json)

| 输入和操作 | 首轮 Python 解析次数 | 重复解析次数 | 首轮耗时（毫秒） | 重复耗时（毫秒） |
| --- | ---: | ---: | ---: | ---: |
| Sprig 首轮附加 | 242 → 122 | 235 → 0 | 2129 → 1619 | 1853.5 → 216 |
| Sprig 工具调用 | 242 → 122 | 235 → 0 | 1944 → 1541 | 1870 → 282.5 |
| Click 首轮附加 | 96 → 49 | 0 → 0 | 718 → 569 | 108.5 → 107 |
| Click 工具调用 | 96 → 49 | 0 → 0 | 733 → 565 | 163.5 → 170 |
| Requests 首轮附加 | 66 → 36 | 0 → 0 | 320 → 276 | 62.5 → 65.5 |
| Requests 工具调用 | 66 → 36 | 0 → 0 | 322 → 241 | 88 → 86.5 |

Sprig 的缓存使用从 79,434 增至 182,797 字节。两个较小项目原本就能装入缓存，重复耗时有升有降。耗时包括固定回复的本地请求准备和文件扫描，受同期机器负载影响，不能代表网络延迟、模型速度或修复成功率。解析次数依赖文件内容、调用预算和目录遍历顺序。

按下面的命令从完整 Git 历史导出 121 个模块的固定输入。准备好 [Click](repository-task-benchmark.md) 和 [Requests](requests-task-benchmark.md) 的私有夹具。复测旧代码时，在相同代码树的 `scripts/` 中放入新版[回放脚本](../scripts/benchmark-ranked-cache.py)。协议可替换为 `messages` 或 `responses`。

```sh
git -c core.autocrlf=false archive --format=tar --output=../sprig-121.tar 459aa5fba1bf6df1ede57f96ee01e42398cfae0b -- src/sprig_agent
uv run --locked python -I -B scripts/benchmark-ranked-cache.py --sprig-archive ../sprig-121.tar --click ./click-pinned --requests ./requests-pinned --protocol chat_completions
```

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
