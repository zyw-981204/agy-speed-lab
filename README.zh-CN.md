# AGY Speed Lab (`agy-speed-lab`)

[![CI](https://github.com/zyw-981204/agy-speed-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/zyw-981204/agy-speed-lab/actions/workflows/ci.yml)

**零依赖的 Antigravity CLI (`agy`) 提速与省 Token 工具箱（v0.2）。**

[English](README.md) | 简体中文 | [基准报告](benchmarks/RESULTS.md) | [更新日志](CHANGELOG.md)

---

## v0.2 核心升级

- **硬锁 9 KB 上限（`max_bytes: 9216`）并取消行数悬崖（`max_lines: 0`）**：严格低于 Antigravity 宿主约 **10,261 B** 的原生截断线，彻底消除“包装器压缩后又被宿主腰斩”的双重截断问题。
- **内容分类压缩（`enabled_classes: ["noisy"]`）**：按内容特征（命令为辅）将超限输出分为 `noisy | diff | structured | unknown`。默认仅压缩 `noisy`（构建/测试/安装/进度条噪音日志）；`diff`、`structured`（JSON/HTML/表格/CSV）与 `unknown` 原样透传给宿主、不落 spill。
- **20% 原生对照组（`holdout_pct: 20`）**：按会话标识做稳定 SHA-256 哈希，20% 会话整段走宿主原生截断，为 `agy-speed report` 持续积累 **每 100 条超限输出引发的额外回读轮次**（`compactor` vs `native_truncation`）基线（注：当前报表中的原生组汇总混入了全部输出类别与非 holdout 会话，真实因果对照需待 20% holdout 样本积累后按输出类别分层评估）。
- **单遍流式提取 + 缺口必可见不变量**：实时维护精确行号 `L{n}`、首尾报错块（带前后 2 行上下文）与测试汇总；即使处于只读沙箱或写 spill 中途遇 `ENOSPC` 也不丢前半段与中段错误；任意行号断层必输出显式 `sed -n` 省略标记；`0700/0600` 权限与白名单命令脱敏统计；POSIX `128+sig` 退出码；后台孙进程不卡 EOF。
- **恢复并行只读命令**：规则层删除“强行拼成一条命令”的旧条款，改为互不依赖的只读检查并行调用，各自独享宿主 ~10 KB 输出预算。
- **移除 `idle_auto_compact` 后台守护进程**：彻底消除与活跃会话并发写冲突的风险；`agy-speed report` 保留只读 Prompt Cache TTL 衰减曲线，规则改为在里程碑且上下文 `>=180k` 时建议手动 `/compact`。

---

## 一分钟安装与体验

```bash
git clone https://github.com/zyw-981204/agy-speed-lab.git
cd agy-speed-lab

# 一键安装插件与 agy-speed 命令行工具（自动平滑迁移 v0.1 配置）
./install.sh
```

查看状态与本机双口径体检报告（纯聚合数值，绝不输出提示词、命令或路径）：

```bash
agy-speed status            # 查看总开关、子功能配置与增量节省统计
agy-speed report --days 14  # spill + output.txt 双重读对比、TTL 曲线与上下文延迟崖
```

按需开关单个能力：

```bash
agy-speed off command_output_compactor # 关闭压缩器（规则同步移除压缩提示）
agy-speed on  command_output_compactor # 开启压缩器
agy-speed sync                         # 重新生成 rules/AGENTS.md 并同步 hooks.json
agy-speed disable-plugin               # 原生总闸，一键全停
```

---

## 仓库结构

| 目录 / 文件 | 作用 |
| :--- | :--- |
| `plugin.json` / `hooks.json` / `experiments.json` | 插件清单、`run_command` Hook 注册、v0.2 功能开关与默认值 |
| `scripts/cmd_compact_wrap.py` | v0.2 内容分类 + 流式 9KB 压缩包装器 |
| `scripts/pre_tool_compact_hook.py` | 极速前置 Hook（敏感命令直通、精确首词/多行跳过、20% 会话 Holdout） |
| `scripts/cli.py` (`agy-speed`) | 统一命令行工具（`status`/`on`/`off`/`sync`/`migrate`/`report`） |
| `benchmarks/run_microbench.py` | 第 1 层：零 API 成本确定性微基准（Hook 耗时 + 7 类负载分类与保真校验） |
| `benchmarks/replay_local_history.py` | 第 2 层：纯本地隐私安全历史回放（含 `spills/cmd-*` vs `output.txt` 北极星对比） |
| `benchmarks/live_ab_bench.py` | 第 3 层：可选在线真机 A/B 测试（默认 `--dry-run`） |
| `tests/` | 完整 `unittest` 套件（P0/P1 不变量、分类器、Holdout、CLI/报表、脱敏扫描） |

---

## 测试与卸载

```bash
# 运行全部单元测试与脱敏扫描
python3 -m unittest discover -s tests -v

# 运行第 1 层微基准
python3 benchmarks/run_microbench.py --markdown

# 卸载插件与命令行软链（同时尽力清理历史 v0.1 守护进程残留；加 --purge-cache 一并删缓存）
./uninstall.sh
```

## 开源协议

MIT License — 详见 [`LICENSE`](LICENSE)。
