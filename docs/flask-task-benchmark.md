# Flask 仓库任务

[五项同模型对照](live-evaluation-paired-20261227.md)和[开发期探索](live-evaluation-trials-20261227.md)分别报告三个 Flask 任务的实际结果。蓝图案例展示了为什么需要在客户端退出后再做独立复验。

三个短任务用来比较相同模型在不同客户端中的实际编辑与验收。每个任务取一个 Flask 上游合并前的版本，保留其源码、测试、许可证和项目配置。验收使用合并后的固定测试。模型看不到修复版源码，运行器不向工作区放入参考补丁。任务描述由 Sprig 独立整理。这些结果只适用于下列输入，不属于 SWE-bench 官方评测。

| 选择器 | 上游问题与修复 | 外部验收 | 原版 → 上游修复版 |
| --- | --- | --- | --- |
| `flask-config` | [#4989](https://github.com/pallets/flask/issues/4989) · [#4992](https://github.com/pallets/flask/pull/4992) | 完整 `test_config.py`，包括二进制 TOML 加载 | 18/19 → 19/19 |
| `flask-blueprint` | [#5010](https://github.com/pallets/flask/issues/5010) · [#5014](https://github.com/pallets/flask/pull/5014) | 完整 `test_blueprints.py`，包括空名称 | 59/60 → 60/60 |
| `flask-routes` | [#5004](https://github.com/pallets/flask/issues/5004) · [#5063](https://github.com/pallets/flask/pull/5063) | 上游 `TestRoutes` 六项和[三个额外检查](../benchmarks/repositories/flask/route_contract.py)，覆盖域名值、排序和普通表格 | 5/9 → 9/9 |
| `flask-routes-v2` | 同一路由任务和起点 | 前九项加[五个布局检查](../benchmarks/repositories/flask/route_layout.py)，覆盖列宽、行对齐、空子域和方法过滤 | 7/14 → 14/14 |

以上是环境校准，跟模型表现分开记录。只要选定测试全部通过、零跳过且验收器保持完整，才算该任务通过。三个任务的分母不同，请逐任务报告。不要将通过用例数简单相加作为任务成功率。

## 准备与复现

项目根目录执行。下方以路由为例。使用另两种选择器时换一个新的外部目录。第一次下载需要网络。源码归档、筛选后文件、提交号、测试名称集合与预期失败项记录在 [cases.json](../benchmarks/repositories/flask/cases.json)。如果上游归档发生变化，先检查原因。

```shell
uv sync --locked --project benchmarks/repositories/flask --python 3.11
uv run --locked --project benchmarks/repositories/flask python -I -B scripts/benchmark-repository-task.py --repository flask-routes --fixture ../routes-pinned --fetch
uv run --locked --project benchmarks/repositories/flask python -I -B scripts/benchmark-repository-task.py --repository flask-routes --fixture ../routes-pinned --self-test
uv run --locked --project benchmarks/repositories/flask python -I -B scripts/benchmark-repository-task.py --repository flask-routes-v2 --fixture ../routes-pinned --self-test
```

新版路由验收沿用同一份源码归档、初始任务和依赖锁。普通表格应保持列序，新列可以放在不同位置。先按实际表头确定列序，再根据预期值计算各列宽度，检查每行起点和分隔线。允许最后一列省略右侧空格。曾有候选把分隔线加倍，旧九项全部通过，新五项全部失败。只检查单词和排序会漏掉这种可见错误。

新版是同一道题的加强验收。运行命令中的 `--repository` 改用 `flask-routes-v2`，换新报告路径。旧报告仍按九项解读。不要把两次运行计为两个不同任务，也不要将旧分母下的结果与新分母直接比较。

使用独立的 Python 3.11、Werkzeug 2.3.8 和 pytest 8.4.2 环境。历史测试将弃用警告视为错误。Python 3.12 下，`pkgutil.get_loader` 的警告会让蓝图测试在构造应用时失败，原版和修复版都只有 2 项通过。3.11 的校准保留了上游警告规则。Click 和 Requests 继续按各自的 Python 3.12 锁运行。

`--self-test` 运行两次固定验收，不调用模型。`--prepare NEW_DIRECTORY` 可单独检查工作区与外部验收目录。外部测试、运行器和固定驱动文件受完整性检查。子进程输出有超时和长度限制，额外失败只公布数量。测试过程中会执行待测代码，普通本机进程不提供针对恶意代码的安全隔离，请使用可信环境并逐次审核操作。

## 真实对照

仅使用自选的可信服务和模型，在进程环境中配置 `SPRIG_BASE_URL`、`SPRIG_MODEL` 和 `SPRIG_API_KEY`，不要把密钥写进参数或结果。下列命令会发送公开任务和代码，并可能计费。每次运行使用新的临时工作区和报告路径。

```shell
uv run --locked --project benchmarks/repositories/flask python -I -B scripts/benchmark-repository-task.py --repository flask-routes --fixture ../routes-pinned --run --client sprig --max-steps 8 --max-tokens 4096 --request-timeout 120 --command-timeout 60 --check-before-task --check-after-edit --independent-post-check --compact-context --preserve-reasoning --recover-output-limit --task-map-bytes 2048 --syntax-guard --report ../routes-sprig.json
uv run --locked --project benchmarks/repositories/flask python -I -B scripts/benchmark-repository-task.py --repository flask-routes --fixture ../routes-pinned --run --client mini --max-steps 8 --max-tokens 4096 --request-timeout 120 --command-timeout 60 --check-before-task --independent-post-check --report ../routes-mini.json
```

两个客户端各用自己的提示、工具和执行循环。mini 通过[逐动作批准的 SDK 入口](mini-task-runner.md)运行。比较前确认模型、初始快照、任务摘要、验收摘要、环境锁、请求和输出上限一致。最终结论使用 `independent_post_check` 并保留客户端自身的结束状态。拒绝、不可用、超时、校准失败与完整性变化必须单列。
