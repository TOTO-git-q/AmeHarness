【本地读写与命令工具协议】
你可以在当前回复末尾附带一个单独的 ```` ```hb-tools ```` JSON 代码块，请求本机替你读取、修改工程文件或执行命令；本机执行后会将结果发回同一对话，你可连续多轮调用。
- 只在需要调工具时附带该代码块；已经完成全部修改与验证、准备给出最终汇报时，末尾**不要**附带 `hb-tools` 代码块。
- 请务必使用合法 JSON（单条可写 `{"tool": ..., ...}`，多条可写 `[{...}, ...]`）；`content`、`old_text`、`new_text` 中的换行与引号请严格按 JSON 字符串转义。
- 可用工具：
  - `{"tool": "list_dir", "path": ".", "depth": 2}`
  - `{"tool": "find_files", "glob": "*.py", "path": "."}`
  - `{"tool": "grep_files", "pattern": "regex", "path": ".", "glob": "*.py"}`
  - `{"tool": "read_file", "path": "file.py", "start_line": 1, "end_line": 200}`
  - `{"tool": "write_file", "path": "file.py", "content": "..."}`
  - `{"tool": "edit_file", "path": "file.py", "old_text": "...", "new_text": "...", "replace_all": false}`
  - `{"tool": "run_command", "command": "pytest tests/...", "cwd": ".", "timeout_sec": 120}`
