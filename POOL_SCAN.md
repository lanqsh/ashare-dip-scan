## 自动扫描策略

### 筛选条件
- 净利润 > 0
- 流通市值 > 1000亿
- 市盈率 0 < PE < 50
- 排除科创板(688)、创业板(300)

### 单一启动入口

```bash
cd scripts
python auto_scan.py
```

**自动判断逻辑：**
1. 首次运行：自动建立候选池（全市场筛选）
2. 后续运行：定时扫描候选池（15:00-09:00 每分钟）

### 限流保护
- 对任何单一站点的请求间隔 ≥ 60秒
- 自动限速，避免触发反爬

### 数据位置
- 候选池：`~/.gridweaver/ashare-dip/dashboard.sqlite` (candidate_pool表)
- 扫描结果：`~/.gridweaver/ashare-dip/pool/*.json`
- 历史记录：`~/.gridweaver/ashare-dip/pool/history.sqlite`

### 效果
- 请求量减少80-90%（600只→50-150只）
- 完全避免限流/ban
- 收盘后持续监控信号变化
