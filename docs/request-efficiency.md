# 重复读取与请求前缀

当模型先读第 1 到 90 行，再读第 25 到 104 行，前后重复了 66 行。Sprig 可以在旧结果中保留第 1 到 24 行，并注明第 25 到 90 行在哪条后续结果里。后一次读取仍完整发送。对话和磁盘会话保存两份原始记录。

## 选择设置

在个人配置或可信 profile 的 `[context]` 中设置，默认都关闭。项目配置无权改变这两项。命令行可以用 `--deduplicate-reads`、`--stable-prefix` 或相应的 `--no-…` 覆盖。恢复原会话时可切换。

```toml
[context]
deduplicate_reads = true
stable_prefix = false
```

- **接近上下文上限**时优先试 `deduplicate_reads`。它能合并一页搜索结果里重叠的上下文。对于多次完整读文件，它按请求重新计算，独立于 `compact`。只有重复较多才会缩短旧结果。
- **服务支持前缀缓存**时先单独试 `stable_prefix`。它把每轮步数和可选进度提醒放到末尾的应用提示。内容明确标明没有新任务或批准。对 Chat Completions 和 Responses，这是末尾的用户角色文本。Messages 会按协议将相邻用户内容合并，工具结果仍在提醒前。若供应商不接受这种消息排列，请关闭此项。
- **两个开关一起用**也能缩短请求，但一旦更改早先的读取，前缀会从那里分叉。固定规则、用户指引、工具列表、版本复核、后台状态、摘要和历史压缩都可能改变前缀。具体效果取决于请求与供应商。可对照 [OpenAI](https://developers.openai.com/api/docs/guides/prompt-caching) 和 [DeepSeek](https://api-docs.deepseek.com/guides/kv_cache) 的缓存说明。

在终端运行 `/context`，启用任一项后可以查看 `trailing_budget`、`shared_reads` 和 `shared_read_bytes_saved`。最后一项只计算重复读取节省的编码字节。预览按下一次提交计算，后续工具和引导仍会改变请求。两项开关都不会修改执行权限、增加请求轮数或更换模型。

## 同页搜索结果

用 `grep` 或 `search` 请求 `content` 模式和正数 `context` 时，`shared_context` 表示这页共用的上下文半径。每个命中仍有文件路径、物理行号和完整行文本。`before` 紧接在这一行前面，`after` 紧接在它后面。相邻命中已经展示过的行不再重复。比如第 4、5 行都命中、半径为 2，就能从两条记录依次读到第 2–7 行。相同文本出现在两个位置时仍会展示两次。

只有新命中能放入结果时才会合并。如果项目指令挤占请求预算，最后一个保留命中的后文会恢复。权限、文件检查、每文件匹配上限和编辑时的版本验证均照常生效。会话保存当时生成的这页结果，切换设置不会重写历史。`shared_read_bytes_saved` 只计跨消息的文件读取。

可用 `uv run --locked python -m unittest tests.test_shared_search -v` 复核。在 100 行连续匹配的 `dense.py` 上，`context=2`、输出上限 16000 字节，关闭时返回 66 条命中，开启时返回 100 条且保留文件版本。该例衡量单页信息量，实际收益取决于路径、命中间隔和可用的上下文。

### 发给模型的搜索结果

同一个开关还会缩短 `content` 搜索发给模型的 JSON。连续命中同一文件时，只写一次路径。按 `match_columns` 顺序读每一行即可恢复原记录。例如下面两行都在 `lib/a.js`，行号分别为 12、18。

```json
{"match_columns":["line","text"],"matches":[{"path":"lib/a.js","rows":[[12,"start()"],[18,"stop()"]]}]}
```

有上下文时增加 `before` 和 `after` 两列。匹配顺序、截断标记、跳过计数、版本和符号等元数据都保留。只处理能配对的完整工具批次，遇到脱敏标记、不熟悉的字段、超过 65,536 个字符的结果，或者节省不足 128 个请求字节时保持原样。分组本身不会扩大单次搜索范围。工具返回值、编辑所需的版本和会话内容都不改写。

在 `/context` 查看 `grouped_searches` 与 `grouped_search_bytes_saved`，两项只计算当前预览里实际发出的分组结果。它们与 `shared_read_bytes_saved` 分开计数。

用[固定的 Commander.js 基础快照](commander-task-benchmark.md)运行以下离线回放。只复制七个源码文件，依次查找 `option` 和 `help`，忽略大小写。三个协议各用流式和非流式配置，比较完全相同的历史和工具列表。

```shell
uv run --locked python -I -B scripts/benchmark-search-requests.py ../commander-pinned
```

每次两页分别返回 139 和 145 条命中，两页均已截断。脚本逐条还原并比对原始结果。六次回放共 18 个请求，序列化体积从 425,664 降至 295,578 字节，减少 30.56%。这里只测量了本地生成的请求体，没有测量供应商计费、响应时间或解题率。

## 多次读文件的边界

可用 [`/usage` 的缓存明细](request-usage.md)对照实际服务返回的用量。缺失或相互矛盾的数值保持未知。

1. 只检查最近 48 条消息中本次用户输入之后已闭合的工具组，保护最近 `keep_recent_messages` 条。可以穿过列目录、文件匹配、检索和项目地图。遇到执行命令、编辑等其他操作或无法验证的读取时停止。
2. 只处理带有效读取标识的完整文本或完整连续行窗口。路径、文件 SHA-256、读取标识、行号显示方式、总行数和重叠区文本必须相同。保留 CR、LF、CRLF 和 Unicode。跳过字节分页、符号窗口、多段读取、截断、错误和已脱敏的内容。每条结果最多检查 65536 个字符，累计保留至多 32768 行作比较。
3. 每条替换至少节省 128 个编码字节。旧结果用 `shared_lines` 指向一条完整的后续结果。如果多次读取覆盖不同区域，`shared_ranges` 可按行号指向 2 到 8 条完整结果。相对最好的单段方案还要再节省至少 128 字节才会使用多段。独有行按原坐标保存在 `unique_lines` 中。缩短的结果没有可用的 `read_id`，不会成为其他引用的目标。提交编辑仍要核对当前版本并重新申请批准。
4. 若去重后仍越过压缩触发点或硬上限，会用原始历史走已有的预算流程。强制压缩、分页预估和待续字节页不应用这一步。每次发送都计算实际协议的请求大小，修改模型工具菜单后也遵守上限。

### 先读一大段，再分开复查

比如先读第 1 到 140 行。之后从头复查到第 50 行，再读 51 到 85、86 到 140 行。早先的结果只需要给出三个工具调用 ID 和对应行号。若复查窗口重叠，按尚未覆盖的第一行选择能延伸最远的完整窗口。只覆盖一部分时，中间的空隙和前后仍保留原文。

2026 年 12 月 29 日用两份固定源码[回放并记录每种配置](benchmarks/read-ranges-20261229.json)。每行合计三种协议各自的流式和非流式请求，关闭稳定前缀。每种配置共 7 个请求，先读 1–140、201–240、270–299 行，再按上面的三段复查，最后返回文字。表内为发出的请求体字节数。

| 源文件 | 关闭去重 | 原有单段引用 | 支持多段引用 |
|---|---:|---:|---:|
| Click `src/click/core.py` | 753,636 | 719,148 | 693,864 |
| Requests `src/requests/models.py` | 679,740 | 646,824 | 625,242 |
| 合计 | 1,433,376 | 1,365,972 | 1,319,106 |

这组固定读法比原有单段引用少发 46,866 字节，约 3.43%。最后一个请求汇总从 269,982 降至 236,394 字节。启用稳定前缀时总节省量同为 46,866 字节。下方原有的重叠场景中，两版请求大小一致。回放使用脚本回复，不能据此推算模型正确率、时延或实际费用。

在下方两条基准命令后加 `--pattern split` 即可复查分段场景。用 `uv run --locked python -m unittest tests.test_shared_ranges tests.test_request_efficiency` 可以同时复核混合换行、重叠顺序、去重边界及本机 HTTP 服务上的逐次写入确认。

## 离线回放

使用已验证的 [Click](repository-task-benchmark.md) 和 [Requests](requests-task-benchmark.md) 基础快照。分别只取 `src/click/core.py` 和 `src/requests/models.py`，在只读临时目录内让固定脚本通过 Sprig 工具执行六次编号读取，偏移与长度为 `(1,90) (110,50) (170,30) (25,80) (110,50) (215,30)`，第七轮结束。三个协议各用流式和非流式配置。每种设置共 12 次回放，84 个实际序列化请求。没有网络、模型推理、写入目标仓库或执行仓库代码。

```shell
uv run --locked python scripts/benchmark-request-efficiency.py click PATH_TO_CLICK_FIXTURE
uv run --locked python scripts/benchmark-request-efficiency.py requests PATH_TO_REQUESTS_FIXTURE
```

| 设置 | 全部请求字节 | 末轮请求字节合计 | 相邻请求共同历史字节合计 |
| --- | ---: | ---: | ---: |
| 默认 | 1,347,264 | 294,054 | 0 |
| 仅去重 | 1,207,914 | 238,284 | 0 |
| 仅稳定前缀 | 1,354,656 | 295,110 | 726,044 |
| 同时启用 | 1,215,306 | 239,340 | 469,970 |

相邻请求的工具与其他外层字段完全相同时，从第一条开始逐项比较序列化后的完整消息，Messages 的系统块整体算一项。首个不同项及其后内容都计零，未统计半条消息或工具定义的共用字节。因此默认列的零也可能包含部分相同的系统文本。这个指标只用于对照请求结构，不能证明服务端实际命中缓存、节约费用或提高解题成功率。

## 源码对照

- [OpenCode 的压缩时机](https://github.com/anomalyco/opencode/blob/87cd485637992196b3d4f6aafb283a675b739f9b/packages/core/src/session/compaction.ts#L350-L362)考虑到应用后台压缩成果会影响已有前缀。上表将发送体积与前缀分开计算。
- [Aider 的历史切分](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/history.py#L33-L66)为近期消息保留预算。Sprig 沿用已有的近期窗口，只替换更早的读取。
- [Codex 的历史处理](https://github.com/openai/codex/blob/4a2641cb7a1a42dadcddac2aee7302df5d2f9d69/codex-rs/core/src/context_manager/history.rs#L806-L831)区分当前模型可见历史和持久化记录。Sprig 同样保留原始记录，复核时可以检查原文。
