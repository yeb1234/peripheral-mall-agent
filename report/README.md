# P4Gear 报告目录

本目录是仓库唯一的报告落盘位置，所有测试、压测与质量门结果都写到这里，避免散落在 `docs/` 或临时目录。

## 当前主报告

| 文件 | 内容 |
| --- | --- |
| `P4_QUALITY_REPORT.md` / `P4_QUALITY_REPORT.html` | 150 条质量套件的汇总报告（人读版） |
| `PERFORMANCE_LOG.md` | 各轮调试前后的性能变化、阶段对比、路径拆分与复跑波动 |
| `p4_quality_results.json` | 汇总指标、五个 suite 的索引与运行元数据 |
| `p4_e2e_results.json` | E2E 对话 54/54 |
| `p4_tools_results.json` | 工具注册与契约 35/35 |
| `p4_nlu_results.json` | NLU 24/24 |
| `p4_security_results.json` | 安全与合规 36/36 |
| `p4_system_results.json` | 系统质量 1/1 |

## 辅助报告

`test_report.*`、`bridge_test_report.json`、`source_test_report.json`、`loadtest_*.json`、`p4_smoke_results.json` 是辅助冒烟与压测产物，保留用于对照；当前质量门以 `p4_*` 与 `P4_QUALITY_REPORT.*` 为准。

## 生成方式

```powershell
cd backend
$env:DATABASE_URL='postgresql+asyncpg://p4:p4pass@127.0.0.1:12500/p4agent'
$env:CACHE_BACKEND='redis'
$env:REDIS_URL='redis://127.0.0.1:12600/0'
$env:STORAGE_DIR='storage'
$env:PGVECTOR_ENABLED='true'
$env:PYTHONPATH='.'
python scripts\eval_p4.py --suite e2e
python scripts\eval_p4.py --suite tools
python scripts\eval_p4.py --suite nlu
python scripts\eval_p4.py --suite security
python scripts\eval_p4.py --suite system
python scripts\build_quality_report.py
```

报告目录只放结果，不放密钥、日志与本地运行数据；`backend/.env` 与 `interview/` 均由 `.gitignore` 排除。
