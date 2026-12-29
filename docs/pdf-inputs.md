# 一次性发送 PDF

先确认当前模型支持 PDF，并核对服务商的数据保留规则。含敏感信息的文档请在本地检查、脱敏后再选。

在 TUI 或 chat 输入一行，按 Enter。

```text
/pdf docs/需求说明 v3.pdf -- 列出接口错误码及所在页
/pdf --pages 2 3 docs/需求说明 v3.pdf -- 比较两页的时序图
```

TUI 输入 `/pdf 需求` 后按 Tab 能查找工作区内的路径。选中文件只会填入路径和 ` -- ` 分隔符。填好问题，再按 Enter 提交。Esc 取消后可以继续修改草稿。普通消息可以在任务执行期间继续引导，PDF 要等空闲后单独提交。

在终端运行时先选服务商和模型。下面给完整请求留出最多 2 MiB。

```sh
uv run --locked sprig --cli --max-context-bytes 2097152 --pdf "docs/需求说明 v3.pdf" "列出接口错误码及所在页"
uv run --locked sprig --cli --max-context-bytes 2097152 --pdf-pages "docs/需求说明 v3.pdf" 2 3 "比较两页的时序图"
```

一次只选一个文件。路径相对于工作区，使用正斜杠。名称以 `.pdf` 结尾，不能以连字符开头或包含分隔符 ` -- `。需要交互式确认，无法确认时停止。模型不能通过工具请求整份 PDF。启用只读模式的用户仍可主动提交文档。禁用 `read_file` 会阻止这项操作。

## 只发送选中的页面

从 v0.2.0 的 GitHub Release 安装 wheel 时，可在下载并校验后使用以下命令。[uv 的 `--with`](https://docs.astral.sh/uv/concepts/tools/#including-additional-dependencies)把渲染组件装入 Sprig 自己的工具环境。仅发送完整 PDF 时可以省去该组件。

```sh
uv tool install --python 3.13 --reinstall --with pypdfium2==5.16.1 ./sprig_agent-0.2.0-py3-none-any.whl
```

页码从 1 开始，包含首尾两页。一次可发送相邻的 1 至 4 页，只看第 3 页就填 `3 3`。对话里输入 `/pdf --pages 2 3 需求` 再按 Tab 可以选择文件。按页模式面向支持图片输入的模型。它使用 [pypdfium2](https://pypdfium2.readthedocs.io/en/stable/python_api.html) 在本地把页面渲染成静态图片。开发环境的 `uv sync --locked` 已安装该组件。作为工具安装时请选择 `pdf` 可选依赖，例如从仓库根目录执行 `uv tool install ".[pdf]"`。

1. 首次审批框说明要在本地运行的解释器、脚本摘要、文件摘要、页码和限制。**仅打开可信文档**。这是本机用户权限下的原生解析器，可能访问其他文件或网络。只读模式、禁用 `run` 或启用命令沙箱时，程序会拒绝启动渲染。缺少依赖、遇到无效页码、操作取消或渲染失败都不会改发原件。
2. 子进程通过管道接收原件，使用独立临时目录、受限环境和最长 12 秒期限。源文件不得超过 8 MiB 或配置的扫描上限。Windows 使用 512 MiB 的 Job Object 内存上限，Linux 将地址空间限制在 512 MiB 以内。macOS 的 [XNU 内核](https://github.com/apple-oss-distributions/xnu/blob/main/osfmk/vm/vm_map.c) 设置数据段上限时会检查已有的虚拟映射。渲染器用 [进程内存统计](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/proc_info.h) 计算新增额度，从 512 MiB 中扣除启动时的常驻内存，再加到已有的虚拟映射大小上。它保留系统已有的更低上限，无法取得有效统计或应用限制就停止。该设置无法限制全部映射的实际驻留量。这些限制不提供操作系统级隔离。
3. 程序只导出所选页面的像素，长边目标上限为 1536 像素。每页 PNG 最多 1 MiB，整批最多 2 MiB，另受完整 JSON 请求预算限制。内容过大时请减少页数。渲染结果可能与其他 PDF 阅读器不同，表单、覆盖层和标注可能没有按预期显示。请勿用视觉遮挡保护机密内容。
4. 第二次审批显示模型、服务、各页页码、尺寸和 PNG 摘要。确认后才把[规范化 PNG](image-inputs.md) 放入首次请求。原件、未选页面、内嵌文件和原始元数据不会作为附件上传。仍须核对页面上能看见的敏感信息。选择、渲染、审批或基线检查期间文档有变动时，需要重新选择。

## 核对整份原件

1. 程序按工作区路径和排除规则读取，限制为 1 MiB 和 `attachment_scan_bytes` 两者中较小者。检查 PDF 头、结束标记、明文 `/Encrypt` 标记和可识别的凭据。这个有限检查无法验证全部 PDF 结构、检测所有加密方式或定位压缩数据内的秘密。
2. 在实际 JSON 预算中计入 Base64、历史、工具和提示。默认预算 131072 字节，即使原件小于 1 MiB 也可能超限。请求超限会在保存问题、请求批准、执行基线检查和联系服务商之前停止。
3. 核对审批框的路径、大小、SHA-256、目标主机、模型和协议。**确认会发送完整原始字节，包含隐藏文字、旧修订、嵌入附件和元数据**。PDF 内的代码、图像和文字均视为不可信数据。批准后和发送前再次检查文件、权限、版本和内容。版本变化后需要重新选择。
4. 仅首次模型请求携带 PDF。此请求禁止 HTTP 自动重试。后续工具轮次、用户引导、`/continue` 和恢复会话不会重发附件。若需要再看文档，请重新选择并确认。服务商可能保存已收到的数据，停止操作无法收回已发送的请求。

会话可以记录问题、模型引用的文档内容和工具结果。原件只在组装请求时使用，不作为历史附件、摘要或会话恢复数据保存。发送时文件名固定为 `document.pdf`，服务商仍可从原始内容、任务或其他已选择的上下文得知文档信息。

## 三个协议

| 协议 | 请求内容 |
| --- | --- |
| [Chat Completions](https://developers.openai.com/api/docs/guides/file-inputs) | `file` 块，`file.filename` 和带媒体类型前缀的 `file.file_data` |
| [Responses](https://developers.openai.com/api/docs/guides/file-inputs) | `input_file` 块，`filename` 和带媒体类型前缀的 `file_data` |
| [Messages](https://platform.claude.com/docs/en/build-with-claude/pdf-support) | `document` 块，`source.type=base64`、`media_type=application/pdf` 和无前缀的 `data` |

`--file`、`/add`、`@` 继续用于[文本](file-snapshots.md)和[图片](image-inputs.md)。普通文本附件、读取和搜索拒绝以 PDF 文件头开头的内容。检测文件头无法覆盖所有编码、仓库文件、命令输出或额外工具。请使用 `.sprigignore` 排除敏感路径，逐次审核命令。

本地回环测试校验三个协议的 JSON 与流式输入、完整字节、拒绝、文件替换、预算、保密和会话恢复。另用三个不同颜色的真实 PDF 页面核对发送的页序、像素和原件隔离。运行 `uv run --locked python -m unittest tests.test_pdf_inputs tests.test_pdf_inputs_ui tests.test_pdf_pages`。这些检查没有衡量真实视觉模型的理解能力。
