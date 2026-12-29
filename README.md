# 沪深 A 股 ETF 预期现差

从本地 ETF 名单与指数关系表筛选沪深被动股票 ETF，读取交易所每日申赎清单，结合指数行情与 IOPV 候选值进行试算。项目包含 Python 采集与计算程序、测试和本地看板源码。

预期现差（元/最小申赎单位）=（指数最新点位 ÷ 指数昨收 × 昨日基金份额净值 − IOPV）× 当日最小申赎单位。

**当前为试算版本。** 已接入新浪和腾讯的双源盘中试算，按三秒周期计算，页面标出两路行情延迟。公开行情的全量覆盖、授权条件和 IOPV 独立时标仍待核实。计算结果不能直接作为结算差额或收益使用。

## 环境与数据

建议使用 Python 3.12。安装依赖后可先运行无需行情文件的计算测试。

```sh
python3 -m pip install -r requirements-refresh.txt
python3 -m unittest test_quotes.CashTest
```

仓库仅保存代码、非敏感配置和说明。原始工作簿、交易所归档、样本证据、数据库、行情快照和页面构建产物保留在本地。文档中指向 outputs、archive 和 evidence 的链接需要本机数据。新克隆时需自行恢复以下文件，完整回归和历史回放依赖对应日期的原件。

- 按 inputs.py 的 SOURCE 设置，在仓库的同级目录 etf行情爬取 中放置 ETF列表.xlsx 和 ETF行情数据-跟踪指数关系.xlsx。
- 按[技术方案](TECH_SPEC.md)第 3 节生成产品池，参阅[清单手册](PCF_RUNBOOK.md)和[行情与看板手册](MARKET_RUNBOOK.md)更新数据或恢复本地历史目录。
- 前端位于 board。首次构建前将根目录的 board-data.example.json 复制为 board/src/data.json，填入本地已核验的快照及来源。已有该文件时保留原件。构建步骤见 [board/AGENTS.md](board/AGENTS.md)。只在本机运行，避免将行情快照纳入版本控制。

## 代码入口

| 模块 | 用途 |
|---|---|
| inputs.py、universe.py、constituents.py、venues.py | 名单、指数关系及范围核验 |
| pcf.py、pcf_fetch.py、pcf_stage.py、pcf_schedule.py | 清单抓取、预采、校验与调度 |
| market.py、quotes.py、market_feed.py | 启动、公式、原有东财试算和回放 |
| live_feed.py、live_trial.py、live_review.py | 新浪和腾讯分批采集、盘中试算与逐轮离线复核 |
| dashboard.py、board/src/content/dashboard | 本地服务与页面 |
| verify_clock.py、test_*.py | 调度验证与回归测试 |
