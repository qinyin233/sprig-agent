# 使用 Pi SDK 进行同模型仓库对照

`scripts/benchmark-repository-task.py` 的 `--client pi` 使用仓库 npm 锁文件固定的 Pi Coding Agent 1.0.0。可与 Sprig 共享 Click、Flask 和 Commander.js 的任务、起始文件、外部验收程序和调用上限。比较对象是受控的 SDK 会话，结果不能推及包含任意 shell、额外插件和个人配置的 Pi CLI。

## 启动一组对照

[八次真实运行的结果](live-evaluation-pi-20261227.md)包含 Commander.js 两档预算和两道 Flask 任务的独立复验、耗时与失败过程。

以下示例使用 [Commander.js 固定快照](commander-task-benchmark.md)。在仓库根目录运行，准备 Node 24 和 uv。所有模型凭据来自启动终端的环境变量，使用可丢弃的公开夹具。每次写入、每次固定检查和最后的独立验收都需在终端单独核对批准。

```powershell
npm --prefix benchmarks/clients/node ci --ignore-scripts --no-audit --no-fund
uv sync --locked
uv run --locked python -I -B scripts/benchmark-repository-task.py --repository commander --fixture ../commander-sdk --fetch
uv run --locked python -I -B scripts/benchmark-repository-task.py --repository commander --fixture ../commander-sdk --self-test
```

按 [仓库任务的环境说明](repository-task-benchmark.md#运行)配置服务变量。先确认设置了可用的 `SPRIG_BASE_URL`、`SPRIG_MODEL` 和对应的凭据，输出文件必须是新文件。两条命令分别创建独立工作区。实际执行前要核对目标服务和额度。

```powershell
$common = @('--run','--repository','commander','--fixture','../commander-sdk','--stream','--max-steps','8','--max-tokens','4096','--max-context-bytes','131072','--request-timeout','120','--command-timeout','60','--independent-post-check')
uv run --locked python -I -B scripts/benchmark-repository-task.py @common --client sprig --report ../sprig-01.json
uv run --locked python -I -B scripts/benchmark-repository-task.py @common --client pi --report ../pi-01.json
```

## 保留的实现与限制

- 依据 [Pi SDK 文档](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/sdk.md) 和 [完整配置示例](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/examples/sdk/12-full-control.ts) 创建 `createAgentSession`。Pi 生成系统提示、构造 Chat Completions 请求、解析 SSE、选择工具并管理多轮历史。关闭扩展、项目指令发现、自动压缩、自动重试和思考模式。使用内存会话。
- 保留 Pi 的 `read`、`edit`、`write`、`ls`、`find` 定义与结果格式。替换底层文件操作，目录和文件名来自初始快照。用 Node 的 glob 匹配已有文件，不能新增文件。Pi 的精确替换先在内存里生成新文件，再由 Python 核对原文并显示写入差异。可改范围仅限已存在的库源码。
- Pi 1.0.0 在调用自定义文件操作前，会先用 `realpath` 给同一文件的修改排队。在 Node.js 24.24.0 上，直接查询虚拟工作区的绝对路径会被权限检查拒绝。适配器先将相对路径或虚拟绝对路径核对到快照中的文件，再在进程私有目录下生成相应的队列键。模型仍看到虚拟工作区，文件内容只通过 Python 代理读写，每次修改都要独立批准。
- Pi 的标准 `grep` 实现会启动外部进程。保留其输入参数，由 Sprig 的受限 RE2 搜索返回 JSON。用 `run_check` 代替通用命令行，只允许预先固定的验收程序。工具能力、错误提示、分页和请求体大小仍可能影响两方差距。
- Node 进程在独立的临时目录中启动，限制文件系统和子进程权限。真实密钥由 Python 进程持有。转发前将系统提示中的 SDK 安装路径替换为 `/pi-sdk`。只转发固定协议、模型、生成上限和工具集的请求，逐次按序列化字节和调用次数核算。SSE 字节流完整收完后交给 Pi，因此本测试不比较首字延迟。该配置不能作为运行不可信依赖或任意代码的系统沙箱。
- 记录 SDK 启动耗时、请求体字节、HTTP 时间和审批等待。活动计时从 SDK 就绪开始，独立验收的等待和耗时单独处理。Pi 的 `tools` 是会话正常结束时收到的累积工具事件数，提前停止时可查看 `operations` 中的宿主调用。一次编辑可能有多次底层操作。
- `acceptance_passed` 要求会话正常结束且最后一次修改后客户端实际通过固定检查。统一复核成绩看 `independent_post_check`。达到轮次上限、上下文超限或请求出错也可独立复核。两种结论分别记录。结果不含源码、模型文本或凭据。公开分享前应另行剔除服务地址、模型标识和主机信息。

## 无模型回归

安装上述 npm 锁文件后运行以下命令。只用回环 HTTP 和固定回复，验证实际 SDK 的工具选择、编辑、独立批准、拒绝写入、请求上限和服务失败。与代码题正确率分开解释。

```powershell
uv run --locked python -I -B -m unittest discover -s benchmarks/clients/tests -p test_pi_task.py -v
```
