# v0.2.0 候选版实测，两个客户端在相同请求上限下做了什么

2026-12-29，原生 Windows。两道题各跑一对，先后顺序在第二题交换。[数值与校验摘要](benchmarks/release-020-20261229.json)列出本次全部四次运行，包括失败。开发期的[另外 13 次运行](live-evaluation-opencode-20261229.md)使用了不同版本，单独报告。

## 固定检查的结果

先在干净的起始版与参考实现上独立验证，Click 分别为 635/642 和 642/642，Commander.js 分别为 57/66 和 66/66。所有行均对任务副本外的同一组固定检查做独立复验，检查器完整，跳过数为 0。表中“任务”指客户端自身的交付状态。独立复验得分高不一定代表客户端正常交付。

|任务与客户端|请求数|请求总字节|HTTP 秒|审批等待秒|活跃秒|独立复验|任务|
|---|---:|---:|---:|---:|---:|---:|---|
|Click OpenCode|8|501324|222.1|0.0|244.1|635/642|步数用尽|
|Click Sprig|5|283886|597.3|0.0|604.7|635/642|输出截断|
|Commander.js Sprig|6|506831|369.4|38.9|379.9|66/66|验收通过|
|Commander.js OpenCode|8|438853|72.8|0.0|94.4|57/66|步数用尽|

## 为什么两边都是 635/642

Click 原题检查未知子命令、未知选项及相应建议。两边都没有提出写入，原有 7 项失败全部保留，新增回归为 0，公开异常接口也没通过。仅凭分数看不出两个客户端的停止原因。

- OpenCode 在 8 次请求内列目录 1 次、匹配路径 1 次、读取 14 次、检索 6 次。第 8 次后触发步数限制。
- Sprig 第 1、2、4 次收到完整工具调用，共读取 10 次、检索 4 次、匹配路径 1 次。一次读取超出文件末尾。第 3、5 次都收到 `finish_reason=length`，耗时分别为 259.6 秒和 246.7 秒。两次都丢弃了未完成的响应，没有执行其中的操作。两次截断占 HTTP 耗时的 84.8%。完整 token 用量缺失，数值表中留空。
- 第一次截断后 Sprig 自动继续。虽然设置了 `--max-output-recoveries 2`，第二次自动恢复还要求刚有新编辑且其检查明确失败。中间只发生了查询，Sprig 在第 5 次后停止，留下 3 次未用请求。报告中的 `provider_error` 在这里具体指输出上限。有关条件见[输出恢复说明](model-generation.md)和[恢复判定](../src/sprig_agent/agent.py)。

这次只能确定耗时、上限和没有提出修改的事实。截断本身不能证明模型不会修复这道题，也不能据此推断放宽上限一定会成功。

### 可离线重放的故障顺序

[新增的回归测试](../tests/test_generation_options.py)用本机 HTTP 服务固定第 1、2、4 次读取，第 3、5 次返回带编辑提案的截断响应。Chat Completions、Messages、Responses 分别测试普通响应和 SSE，再把恢复上限各设为 1、2、3。共 18 组，均只发出 5 次请求，审批提示为 0，目标文件保持原样，截断提案没有进入下一次请求或已保存的历史。该检查只验证客户端控制流，未调用真实模型。

```sh
uv run --locked python -m unittest -v tests.test_generation_options.GenerationOptionsTests.test_reads_between_two_truncations_do_not_unlock_checked_recovery
```

### 把第五次回复换成已知正确的补丁

[Click 对照测试](../benchmarks/repositories/click/tests/test_output_recovery.py)在两份干净副本中使用相同的前四次预设回复，依次为两次读取、一次输出截断、一次读取。第五次回复决定后续操作。三种协议各跑普通响应和 SSE，共 6 对。每次都用工作区外的真实 Click 检查独立复验。

|第五次预设回复|请求数|任务内写入审批|任务内检查审批|独立复验|原失败修复数|新增失败数|
|---|---:|---:|---:|---:|---:|---:|
|再次截断|5|0|0|635/642|0|0|
|返回四文件参考补丁，第六次提交验收|6|4|2|642/642|7|0|

两组都另外确认一次独立复验，均无跳过。只有测试副本中的指定文件和固定检查由测试代码模拟确认。这个对照说明首次截断后，完整的修改仍能通过 Sprig 的预检、逐文件审批和验收。补丁直接取自参考版本，不能据此判断模型能否自行生成它。

在源码根目录运行以下 PowerShell 命令。已有固定快照时跳过第一条。准备好快照和锁定依赖后，重放只访问本机 HTTP 服务，无需模型密钥。

```powershell
uv run --project benchmarks/repositories/click --locked python -I -B scripts/benchmark-edit-repo.py --fetch .\click-pinned
$env:SPRIG_CLICK_FIXTURE = (Resolve-Path .\click-pinned).Path
uv run --project benchmarks/repositories/click --locked python -I -B -m unittest discover -s benchmarks/repositories/click/tests -p test_output_recovery.py -v
```

POSIX 下将 `SPRIG_CLICK_FIXTURE` 设为快照目录的绝对路径，再执行最后一条命令。此项独立重放需运行 24 次外部检查，按需执行，不增加普通 CI 的运行次数。

## Commander.js 的九项失败是怎样修好的

组合题包含帮助选项分组、父命令和子命令的同名选项来源、Unicode 可变参数三个问题。OpenCode 列目录 3 次、读取 14 次、检索 2 次，8 次请求后未提出修改。独立验收仍有 9 项失败。

Sprig 前三次请求用于读取和检索。第 4 次同时提出三份 `edit_lines`，其中前两份通过预检，第三份的 JavaScript 语法有误，整组均未写入。第 5 次模型重提全部三份，逐项预检和逐文件审批后才写入。编辑后检查得 66/66，第 6 次交付时最终验收和另行批准的独立复验也都是 66/66。

这里提供过一次[只重提失败项](line-patches.md#只重提预检失败的文件)的机会，模型选择了重提全部三项。数值文件的 `edit_preflight_ready` 记录六份提案的预检结果，`tools.edit_lines` 只计实际进入执行的三次。任务内另有两次固定检查，五次审批全部通过。

**耗时也有差距。** Sprig 虽少用两次请求，模型服务报告的输出为 12017 token，OpenCode 为 2377 token。HTTP 耗时相差约 297 秒。两者活跃时间分别为 380 秒和 94 秒，这两个时间对应的交付结果不同。

## 复核方法

- 环境使用 Windows、Python 3.12.12、Node.js 24.11.1，模型是同一 USTC 服务的 `deepseek-flash-2`，通过 Chat Completions SSE 请求。每次最多输出 8192 token，单次请求体最多 524288 字节，网络空闲上限 120 秒、请求总时限 300 秒、命令上限 60 秒。每个客户端每道题最多请求 8 次。没有预填历史、预先运行的客户端基线或自动 HTTP 重发。
- [Click](repository-task-benchmark.md) 选 `click` 原题，[Commander.js](commander-task-benchmark.md) 选 `commander` 组合题。每次重建任务目录。两端的任务、起始文件、检查、依赖和同组参数逐项核对。只有经过逐项批准的写入和固定验收可以执行。独立复验另行批准。
- [OpenCode 1.18.34](opencode-repository-comparison.md) 保留原生 CLI、会话及调度，经七个受控 MCP 工具访问临时副本，禁用原生 shell 及任意路径访问。Sprig 使用自身的系统提示、历史管理和工具。二者给模型看到的上下文不同。这组对照无法估计开放全部工具后的差距。
- 双方使用 `--stream --max-steps 8 --max-tokens 8192 --max-context-bytes 524288 --request-timeout 120 --command-timeout 60 --independent-post-check`。OpenCode 原生请求带有 `stream_options.include_usage=true`。Sprig 另用 `--request-usage --model-commands checks-only --check-after-edit --preserve-reasoning --compact-context --deduplicate-reads --stable-prefix --task-map-bytes 2048 --syntax-guard --python-binding-guard --recover-output-limit --max-output-recoveries 2 --focus-after-inspections 2`。
- 请求字节为累计请求体大小。活跃秒数含 HTTP，已扣除任务内人工审批等待。任务计时和审批数都不含另行执行的独立复验。每格仅一次生成，生成长度和服务等待时间都会影响活跃耗时。
- 运行时从归档提取候选代码，复核文件后才运行。数值文件的 `source.git_subtrees` 与候选提交 `5c859c8` 的三个目录一致。`run_tests_subtree` 专指测量时的测试目录，测量后补充了回归测试和文档。发布前还修复了 Pi 对照客户端的 Node.js 路径兼容性、macOS 的 PDF 按页渲染，以及 Windows 命令输出中 AppContainer 临时目录的遮盖。另修复了命令行打开[已保存目标](goals.md#进程退出后继续)时意外发起请求的问题，这四次对照均从新会话开始。以下命令可检查全部代码差异。数值文件不含密钥、服务地址、本机路径、原始对话、补丁或审批正文。

```sh
git rev-parse 5c859c8:src 5c859c8:benchmarks 5c859c8:scripts
git diff --name-only 5c859c8 v0.2.0 -- src benchmarks scripts
```
