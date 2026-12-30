# 进程与定时任务手册

> 最后更新：2026-12-25（v6 升级 + 概念映射 + K线预热）
> 所有时间均为交易日（周一~周五，节假日由接口空数据自然跳过）。

## 一、计划任务（Windows 任务计划程序）

| 任务名 | 触发时间 | 入口 | 说明 |
|---|---|---|---|
| `\StockMonitor_Start` | 每交易日 **9:25** | [start.bat](file:///d:/trae_projects/stock_monitor/start.bat) → [start.ps1](file:///d:/trae_projects/stock_monitor/start.ps1) | 拉起 T 侧监控 + 量化盘中 runner |
| `\StockMonitor_Stop` | 每交易日 **15:15** | [stop.bat](file:///d:/trae_projects/stock_monitor/stop.bat) → [stop.ps1](file:///d:/trae_projects/stock_monitor/stop.ps1) | 停 runner → T 侧日跑 → 量化日跑 → K线预热 |

## 二、交易日时间轴

```
09:25  start.ps1
       ├── ttrade\main.py          常驻（过夜存活，次日 08:45 自动唤醒）
       └── quant_runner.py         盘中双窗口执行（09:30~10:00 / 14:30~14:55）

09:25~09:30  ttrade runner 内部调用 tplan_gen.py 更新当日 t_plan（非独立进程）

15:00  quant_runner.py 自行退出（15:15 stop 兜底强杀）

15:05  dashboard_server.py 内部线程刷新日级标签（须看板服务在运行）
       失败每 5 分钟重试，直到 17:00 放弃

15:15  stop.ps1
       ├── 杀 quant_runner（PID 文件校验 + CIM 兜底）
       ├── ttrade\main.py --eod     T 侧收盘日跑（幂等）
       ├── quant_daily.py           量化收盘日跑（幂等）
       └── common\warm_kline.py     后台异步 K 线预热（约 20 分钟，断点续传）
```

## 三、进程明细

| # | 进程 | 启动文件 | 执行规律 | 日志 | PID/状态 |
|---|---|---|---|---|---|
| 1 | `ttrade\main.py`（T 侧监控） | start.ps1 | 9:25 启动，**过夜存活**；次日 8:45 醒跑新闻雷达+隔夜汇总，9:00 SVM 日频重训；stop 不杀它 | `monitor.log` / `monitor_err.log` | `data\pids\ttrade_monitor.pid` |
| 2 | `quant_runner.py`（量化盘中） | start.ps1 | 9:25 拉起；09:30~10:00 与 14:30~14:55 两窗口择机执行；15:00 自退，15:15 兜底强杀 | `data\quant\runner_out.log` / `runner_err.log` | `data\pids\quant_runner.pid` |
| 3 | `ttrade\main.py --eod`（T 侧收盘） | stop.ps1 | 每交易日 15:15，一次性；幂等（当日已跑则跳过） | `data\ttrade\ttrade_run.log` | 一次性 |
| 4 | `quant_daily.py`（量化收盘） | stop.ps1 | 每交易日 15:15，一次性；生成量化日报与看板 | `data\quant\quant_run.log` | 一次性 |
| 5 | `common\warm_kline.py`（K 线预热） | stop.ps1 | 15:15 后**后台异步**，约 20 分钟；已缓存自动跳过、断点续传 | `data\quant\warm_kline.log` | 一次性 |
| 6 | `dashboard_server.py`（实时看板） | [dashboard_start.bat](file:///d:/trae_projects/stock_monitor/dashboard_start.bat) | **手动常驻**，监听 `127.0.0.1:8777`；前端 10 秒轮询；内部 15:05 触发日级标签 | 控制台 / `data\pids\dashboard.pid` | 手动 |
| 7 | `holdings_editor.py`（持仓编辑器） | 手动 `python holdings_editor.py` | 常驻 `127.0.0.1:8766`；截图 OCR + 保存同步到 ttrade | 控制台 | `data\pids\holdings_editor.pid` |

### 非独立进程（由上面进程内部调用）

| 模块 | 调用方 | 时机 |
|---|---|---|
| `tplan_gen.py` | `ttrade\main.py` | 每交易日 9:25~9:30 窗口，按竞价/大盘/个股自动更新 t_plan |
| `eod_refresh.py` | `dashboard_server.py` 定时线程 | 每交易日 15:05，失败 5 分钟重试至 17:00 |
| `common\concept_map.py` | `quant/strategies/universe.py`（读）+ 手动刷新 | 概念映射只读；`--rebuild` 手动执行 |
| 月报归档 | **暂无自动化** | 月末手动执行 |

## 四、手动维护命令

```powershell
# K线预热（日常盘后会自动跑；手动补跑也安全，只补缺失）
python -m common.warm_kline
python -m common.warm_kline --codes 600000,000001
python -m common.warm_kline --workers 8

# 概念映射：补缺 / 全量重建（周度建议一次）
python -m common.concept_map
python -m common.concept_map --rebuild

# 实时看板启停
dashboard_start.bat
dashboard_stop.bat

# 单独调策略（只打印动作，不落账不推送）
python run_strategy.py quant
python run_strategy.py quant pick
python run_strategy.py ttrade
```

## 五、进程识别与故障排查

- **PID 文件机制**：`start.ps1` 用 `Start-Process -PassThru` 落盘 `data\pids\<name>.pid`（格式 `PID|启动时间`）；存活校验 = 进程存在 + 名称为 python + 启动时间一致（防 PID 复用误判）
- **本机 CIM 查询 CommandLine 为空**，ps1 里的正则匹配仅作兼容兜底，不要依赖
- **权限问题**：计划任务以高权限启动的进程，普通会话无法 `Stop-Process`，需 `Start-Process -Verb RunAs` 提权
- **残留进程**：低权限杀不掉时，把 `PID|启动时间` 写入 `data\pids\stale_kill.txt`，下次 `start.ps1` 由高权限清理

## 六、日志位置汇总

| 日志 | 路径 |
|---|---|
| T 侧监控 | `monitor.log` / `monitor_err.log` |
| T 侧日跑 | `data\ttrade\ttrade_run.log` |
| 量化盘中 runner | `data\quant\runner_out.log` / `runner_err.log` |
| 量化日跑 | `data\quant\quant_run.log` |
| K 线预热 | `data\quant\warm_kline.log` / `warm_kline.err.log` |
