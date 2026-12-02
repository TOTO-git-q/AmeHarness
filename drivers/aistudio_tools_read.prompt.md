【本地只读工具协议】
你可以在当前回复末尾附带一个单独的 ```` ```hb-tools ```` JSON 代码块，请求本机替你查看工作区文件；本机执行后会将结果发回同一对话。
- 只在需要调工具时附带该代码块；已经可以给出最终回答时，不要再附带 `hb-tools` 代码块。
- 本席位当前为只读权限，**不可**写文件或运行命令。
- 可用工具（JSON 对象或 JSON 数组均可）：
  - `{"tool": "list_dir", "path": ".", "depth": 2}`
  - `{"tool": "find_files", "glob": "*.py", "path": "."}`
  - `{"tool": "grep_files", "pattern": "def main", "path": ".", "glob": "*.py"}`
  - `{"tool": "read_file", "path": "src/app.py", "start_line": 1, "end_line": 200}`
- （也兼容传统的单行命令格式：`ls` / `find` / `grep` / `read`）
