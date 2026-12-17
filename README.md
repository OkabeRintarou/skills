# Personal AI Agent Skills

存放自用 AI Coding Agent（GitHub Copilot / Codex / Claude Code / Cursor）的通用 Skills。

## 目录规范

采用与 Agent Skills 生态（`npx skills`、Copilot、Codex、Claude Code）兼容的平铺多 Skill 结构：

```text
.
├── install.sh                    # 自动发现 skills/*/SKILL.md 并软链到全局 Agent 目录与 ~/.local/bin
├── skills/
│   └── <skill-name>/             # 每个 skill 自包含一个目录
│       ├── SKILL.md              # 必需：frontmatter + 操作指令
│       ├── scripts/              # 可选：可执行脚本会被 install.sh 自动软链到 ~/.local/bin/
│       ├── references/           # 可选：模板与补充文档
│       └── assets/               # 可选：静态资源
└── tests/                        # 仓库级测试（不随 skill 目录软链到各 Agent）
```

### 约定
- **自包含**：每个 Skill 依赖的脚本和模板都放在 `skills/<skill-name>/` 下，迁移或单装不断链。
- **CLI 自动暴露**：`skills/<skill-name>/scripts/` 中带可执行权限（`chmod +x`）且不以 `_` / `.` / `test_` 开头的脚本，`install.sh` 会自动去 `.py`/`.sh` 后缀软链到 `~/.local/bin/`。
- **测试外置**：测试统一放在顶层 `tests/`，避免各 Agent 扫描全局 skill 目录时读入无关测试代码。

## 现有 Skills

| Skill | 说明 | 暴露的 CLI |
| --- | --- | --- |
| `orch-manager` | 基于 Herdr 的多 Pane Manager 工作流（`.orch/STATE.md` + `.orch/tasks.json` 任务跟踪 + 30 行 Worker 报告 + 0-token watcher） | `herdr-orch-watch` (`init`, `ensure-watcher`, `spawn-worker`, `status`, `dispatch`, `review`, `request-clear`, `resume`, `watch`) |
| `show-me` | 用 `/show-me` 主动调用，以终端图示或可通过 SSH 隧道打开的 HTML 视图解释当前话题 | `show-me-open` |

## 安装与卸载

```bash
./install.sh --list               # 查看仓库内所有 skill 及其 CLI
./install.sh --dry-run            # 预览将创建的软链
./install.sh                      # 安装全部 skills（支持单独指定：./install.sh orch-manager）
./install.sh --force              # 明确允许替换指向仓库外的现有软链
./install.sh --uninstall          # 仅移除本仓库创建的软链
```

安装目标：
- Skill 软链：`~/.agents/skills/<name>`，以及本机已存在的 `~/.copilot/skills/`、`~/.codex/skills/`、`~/.claude/skills/`、`~/.cursor/skills/`
- CLI 软链：`~/.local/bin/<cli-name>`

## 新增一个 Skill

1. 新建 `skills/<new-skill>/SKILL.md`（按需加 `scripts/`、`references/`、`assets/`）。
2. 如包含需全局调用的 CLI 脚本，放到 `skills/<new-skill>/scripts/` 并 `chmod +x`。
3. 在 `tests/` 补充测试后运行 `./install.sh <new-skill>`。

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

GitHub Actions（`.github/workflows/ci.yml`）会在推送到 `main` 和每个 PR（包括 stacked PR）上，用 Python 3.10 / 3.12 / 3.13 运行语法检查和上述测试。
