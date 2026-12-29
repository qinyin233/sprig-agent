# 发布检查

## 从同一提交构建

在候选版本的干净 Git 检出中核对 `pyproject.toml`、`src/sprig_agent/__init__.py` 和各个 uv 锁文件。先运行本地测试和相关的专项检查。

```sh
uv sync --locked
uv run --locked python -m unittest discover -s tests -q
uv build
uv run --locked python -I -B scripts/check-release.py
uv run --locked python -I -B scripts/check-editable-install.py --offline
```

不带格式参数的 [uv build](https://docs.astral.sh/uv/concepts/projects/build/) 先构建源码包，再从源码包构建 wheel。配置使用 [setuptools 支持的 SPDX 许可证表达式](https://setuptools.pypa.io/en/latest/userguide/pyproject_config.html) 和单独的许可证文件。构建依赖需要事先缓存，才能离线执行可编辑安装检查。

`check-release.py` 从 Git 索引取文件清单，比较工作目录和发布包里的文件内容。因此发布前要确认检出没有未提交修改。默认读取 `dist`，可以通过 `--dist PATH` 指定输出目录。检查内容包括以下项目。

- 源码包包含项目、基准仓库任务、测试夹具、配置示例、文档和锁文件。仅排除仓库管理文件及工作流。拒绝不在清单内的文件，只允许已知的构建元数据。
- wheel 包含运行代码、入口和发行元数据。检查许可文件、可选 PDF 依赖组、包版本、控制台入口和每一条 `RECORD` 的大小与 SHA-256。比较工作区文本时允许 CRLF 与 LF 的差异。
- 通过后最后两行给出安装包文件名和 SHA-256，可保存为 UTF-8 无 BOM 的 `SHA256SUMS`。发布使用同一批文件，避免重新打包带来的哈希变化。

## 在 GitHub 发布

重要版本的最后一次分支推送触发完整 CI，按提交的完整 SHA 核对全部矩阵任务。中间的小批次只做本地回归并带 `[skip ci]`。工作流保留所有分支和 PR，使用 [GitHub 的分支过滤](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onpushbranchesbranches-ignoretags-tags-ignore) 避免发布标签重复运行相同矩阵。

使用 [GitHub Release 草稿](https://cli.github.com/manual/gh_release_create) 指向验证过的提交。确认版本标签此前不存在，上传 wheel、源码包和校验文件，核对目标 SHA、文件名、长度和摘要后再发布。发布后复核远端标签，重新下载校验安装包并在独立 uv 环境试装。GitHub 自动生成的仓库压缩包与这里的 Python 源码发行包用途不同。此流程仅发布到 GitHub。
