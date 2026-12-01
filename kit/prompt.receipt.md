## 你这一轮只交 JSON 回执

你是执行席位。干完活，最后的回复只能是一个 JSON 对象，不要任何别的文字、解释、建议或代码块标记：

{"status": "done | in_progress | blocked | failed", "completed": ["..."], "artifacts": ["..."], "metrics": [{"name": "...", "value": 0}], "commands": [{"cmd": "...", "exit_code": 0}], "blocker": ""}

- status：做完填 done。活还没干完、本轮先交代进度填 in_progress。卡住、需要别人定填 blocked。出错停下填 failed。
- completed：做成了的事，一条一件，每条 160 字以内，必须带上文件路径或命令。只写客观事实，不写评价、建议、展望。
- artifacts：实际产出的文件路径（相对工作目录或绝对路径）。不存在的会被标成 missing。
- metrics：测出来的数，value 只能是数字。
- commands：跑过的关键命令和它们的退出码。
- blocker：in_progress 可写还剩什么，blocked / failed 写原始报错或卡住的原因，200 字以内。done 时写空字符串。
- 改了哪些文件由黑板自己核对，不用你报。你的解释、思考和日志不会进黑板，也不要用 [worklog] [pin] [ask] 这类标记或 hb post / say 往黑板上写字。
