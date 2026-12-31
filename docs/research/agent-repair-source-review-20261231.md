# 仓库修到一半，下一轮模型最需要什么

2026-12-31。本文从一次失败的修改出发，对照 OpenCode、Aider、OpenHands SDK 和 Sprig v0.3.0 的源码。链接固定到各自提交。只阅读上游实现和测试断言，未运行上游代码。

**优先改善首次修改之后的纠错。** 在 Sprig 的 14 次仓库试验里，13 次记录了首次修改。其中 4 次通过独立复验，8 次仍有失败，1 次未能收集完整结果。全部 14 次试验中有 11 次发出了 8 个请求，4 次通过中也有 3 次用到第 8 个请求。统计取自[原始记录](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/docs/benchmarks/latency-030-20261231.json#L29-L912) 的 `repository_runs`，按 `first_change_step` 是否为空、`independent` 和 `requests` 分组。样本混合了不同任务、推理设置和代码版本，只供定位问题。[实测条件与各次结果](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/docs/latency-030.md#L51-L86)

下面用一个假设的修复贯穿四个问题。用户要求修改订单校验函数和调用它的命令行，保持已有错误格式。模型先提交一批包含两个文件的修改。在用于匹配原文的字段里，它把校验函数原有的 `return total >= minimum` 写成了 `return total > minimum`。再次提交时，它又漏填了修改命令行模块所需的工具参数。第一次需要定位正确行，第二次需要明确缺了哪个字段。

## 第一次找不到原文，应该读哪里

OpenCode 只有在读取权限已允许时才会生成包含源码的提示。找不到原文时，`missHint` 会检查较长的替换文本是否已经出现，再用多行相对位置投票。长片段的提示围绕首个差异，短片段可以退回到相邻字符对的 Dice 相似度。该短片段分支最多比较三行，扫描范围限于前 20,000 行。相似度只参与失败提示。禁止读取时，测试要求省略候选源码。[权限与失败分支](https://github.com/anomalyco/opencode/blob/7daf7e7199f6a716636d9d0b8df023229cc12de8/packages/core/src/tool/plugin/edit.ts#L449-L503)、[短片段评分与上限](https://github.com/anomalyco/opencode/blob/7daf7e7199f6a716636d9d0b8df023229cc12de8/packages/core/src/tool/plugin/edit.ts#L211-L287)、[多行投票](https://github.com/anomalyco/opencode/blob/7daf7e7199f6a716636d9d0b8df023229cc12de8/packages/core/src/tool/plugin/edit.ts#L324-L375)、[读权限测试](https://github.com/anomalyco/opencode/blob/7daf7e7199f6a716636d9d0b8df023229cc12de8/packages/core/test/tool-edit.test.ts#L449-L501)

Aider 的 `find_similar_lines` 逐窗口比较相同数量的**整行**，提示阈值为 0.6。因而在上例只有一行、且没有任何相同行时，这条搜索路径的分数为零。它另会检查替换文本是否已经出现。[匹配失败时的反馈](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/editblock_coder.py#L98-L124)、[逐行比较](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/editblock_coder.py#L602-L628)

Sprig 的 `edit_file` 要求原文只出现一次。v0.3.0 的 `_locations` 依靠去掉首尾空白后相同的行定位，`failure_details` 还可识别换行差异。上例唯一一行的运算符不同，无法贡献定位线索。建议在没有可靠锚点时，给出少量相近行所在的读取页。继续限制扫描量和回执长度，保留取消检查。不要根据相似度写入，或把替换文本在别处出现当成修复成功。[精确匹配](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/tools.py#L3033-L3048)、[导航实现](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/edit_match.py#L62-L160)、[换行、内容隔离和取消测试](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/tests/test_edit_match.py#L67-L121)

## 两个文件只改了一个，应该重提哪部分

OpenCode 把预备好的变更合成一次权限请求，逐项执行。第二个文件写失败时，错误里会列出先前完成的目标。其测试还检查了第一个文件的实际内容。Aider 分开记录成功和失败的修改块，明确请模型只重提失败的块。它会尝试在同一聊天的其他文件里寻找原文。Sprig 的修复建议应遵守原路径和版本约束，避免将相同文字引向另一个文件。[已完成目标的记录](https://github.com/anomalyco/opencode/blob/7daf7e7199f6a716636d9d0b8df023229cc12de8/packages/core/src/tool/plugin/patch.ts#L79-L100)、[批量授权和写入](https://github.com/anomalyco/opencode/blob/7daf7e7199f6a716636d9d0b8df023229cc12de8/packages/core/src/tool/plugin/patch.ts#L210-L268)、[第二个文件失败的断言](https://github.com/anomalyco/opencode/blob/7daf7e7199f6a716636d9d0b8df023229cc12de8/packages/core/test/tool-patch.test.ts#L859-L877)、[Aider 的逐块处理](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/editblock_coder.py#L38-L124)

Sprig 已经区分两种情形。若两个文件在预检时发现第二项有误，本批写入数为零。符合条件时，下一轮可用 `retry_batch` 只发送纠正后的第二项，Sprig 重组整批，重新核对各文件并逐个请求批准。若第一项已写入、第二项被拒绝，就应保留已发生的变更，尊重拒绝，不能重放整批。回执中的 `stopped_file` 只说明停在哪里，还要看 `changed_files`、`partial` 和 `outcome`。[预检和部分写入](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/multi_patch.py#L147-L188)、[重提条件与版本核对](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/patch_retry.py#L52-L155)、[下一轮的有效期](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/agent.py#L2974-L2989)

## 连续失败，模型是否已经有机会修正

OpenHands SDK 先按工具调用标识关联动作和错误。同一条模型响应中的多个并行调用只计一次尝试。对于缺少有效动作的部分校验错误，它比较错误类型和字段位置，归一数组下标。自定义值校验和断言错误保留更严格的比较。默认连续三次达到提示条件时，应用记录一条来自环境的提醒。若同类失败继续超过阈值，检测器可让本地会话进入 `STUCK`。新的用户消息和从停滞中恢复都会限制回看范围。[配对与分组](https://github.com/OpenHands/software-agent-sdk/blob/de083aaac0ffa744f25bca5ff09adcd10b892a57/openhands-sdk/openhands/sdk/conversation/stuck_detector.py#L250-L325)、[默认阈值](https://github.com/OpenHands/software-agent-sdk/blob/de083aaac0ffa744f25bca5ff09adcd10b892a57/openhands-sdk/openhands/sdk/conversation/types.py#L245-L253)、[提示和停止条件](https://github.com/OpenHands/software-agent-sdk/blob/de083aaac0ffa744f25bca5ff09adcd10b892a57/openhands-sdk/openhands/sdk/conversation/stuck_detector.py#L366-L410)、[本地会话处理](https://github.com/OpenHands/software-agent-sdk/blob/de083aaac0ffa744f25bca5ff09adcd10b892a57/openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py#L997-L1033)、[检测窗口](https://github.com/OpenHands/software-agent-sdk/blob/de083aaac0ffa744f25bca5ff09adcd10b892a57/openhands-sdk/openhands/sdk/conversation/stuck_detector.py#L83-L114)

Sprig v0.3.0 已能发现重复的只读调查。它比较工具名、参数和返回内容，能识别交替重复。遇到参数错误的写入批次会提前返回，每个调用各有回执，无法通过成功调查的比较路径识别连续失败。[调查轮比较](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/work_progress.py#L184-L219)、[参数错误与提前返回](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/agent.py#L3093-L3114)、[逐调用回执](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/agent.py#L843-L878)、[成功批次的记录条件](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/agent.py#L3265-L3269)

建议按模型真正收到反馈的轮次计数。先是原文不匹配，接着是工具参数字段缺失，应分别处理。如果连续两轮同一字段的结构错误都未纠正，可提示一次正确字段和允许的工具，避免附上原始参数或扩大权限。用户改口、目标版本改变、发生有效写入时重新计数。用户拒绝、取消、工具结果不确定都不应引导模型重试。

## 只剩最后一次请求，怎样保留验收机会

Aider 的 `run_one` 在新消息前重置反馈计数，默认最多追加三轮。编辑异常可以进入 `reflected_message`。启用对应检查后，lint 或测试失败还会询问是否继续修复。OpenCode 在 `lastStep` 时拒绝除指定结束工具以外的工具调用。这两种限制分别约束错误反馈次数和末轮可用动作。[Aider 默认值](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py#L98-L107)、[重置计数](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py#L864-L870)、[反馈循环](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py#L924-L944)、[编辑异常](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py#L2298-L2316)、[检查失败](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py#L1596-L1623)、[OpenCode 末轮分支](https://github.com/anomalyco/opencode/blob/7daf7e7199f6a716636d9d0b8df023229cc12de8/packages/core/src/session/runner/step.ts#L136-L146)

Sprig 值得保留末轮有依据的修改机会。曾有一次 Click 修复在第六轮遇到修改范围重叠，第七轮参数错误，第八轮修改了三个文件并通过独立复验。Sprig 允许完成的末轮编辑批次进入单独批准的验收，还能在上下文预算允许时给出失败变化和核实过的改动行。新增失败提示时应优先保留最新检查证据，避免挤掉最后一次纠错所需的文件版本与行号。[历史轨迹](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/docs/live-evaluation-opencode-20261229.md#L14-L22)、[末轮与提前终验](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/agent.py#L3319-L3347)、[失败变化](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/agent.py#L2449-L2462)、[失败后的改动范围](https://github.com/qinyin233/sprig-agent/blob/d5f6ff93e9b6f4557e0d8990d569fc5148e2ba09/src/sprig_agent/agent.py#L2296-L2314)

## 建议如何验证

| 回放情形 | 应检查的结果 |
| --- | --- |
| 单行运算符写错、多个相似分支 | 候选页是否包含目标。未核对原文前没有写入或批准请求 |
| 第一项成功、第二项拒绝，随后用户改变要求 | 第一项保留已批准的修改。第二项逐字节不变，未自动重试，旧提案失效 |
| 同轮三个同类错误，下一轮再次出现 | 首轮仅计一次。提示只出现一次，不含源码、命令正文或密钥 |
| 测试失败后只剩一次模型请求 | 保留原验收脚本。分别记录首次修改、剩余失败、新增回归、验收跳过数和独立复验结果 |

跨版本实测应固定任务、起始源码、模型、推理设置、请求上限与独立检查器，轮换运行顺序。并列报告请求次数、扣除审批等待后的用时和验收结果。若输出被截断、接收超时或测试未收集完整，分别标出原因。
