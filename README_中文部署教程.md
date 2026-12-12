# 币安合约智能监控 V2（激进筛选 / 全市场 / 人工下单）

## 功能
- 扫描币安 USDⓈ-M 全部交易中 USDT 永续合约的已收盘 15 分钟 K 线。
- 计算做多分、做空分、风险分；筛选方向明确且风险未超阈值的观察机会。
- 通过 ATR 估算入场观察区间、止损、两个止盈参考位。
- 可选 Telegram 推送；iPhone Safari 添加到主屏幕。
- 不连接交易账户，不下单，不需要币安 API Secret。

## 重要的数据覆盖说明
为了兼顾全市场覆盖与币安接口频率：每轮对全部合约扫描K线和资金费率；仅对优先候选（默认80个，可用 ENRICH_LIMIT 调整）补充 OI 历史、多空账户人数比、主动买卖量比。候选外合约的这些字段会显示为缺失，评分不会假装有数据。大户持仓多空比为可选项：创建币安只读 API Key 后填入 BINANCE_API_KEY；不要授予交易/提现权限，不需要 Secret。接口可用性和账户地区限制以币安当前文档为准。

## 风险偏好
本版采用激进机会筛选阈值，但不是高杠杆配置器。方向分达到 ALERT_SCORE（默认72）、多空分差至少15且风险分不高于 RISK_MAX（默认69）才会输出“考虑做多/做空”。风险分高、关键数据缺失或方向不清晰时会显示等待。ATR计划仅供参考，不是实时挂单价格或收益承诺。

## 云端部署（Railway示例）
1. 解压 ZIP，将整个文件夹上传到 GitHub 新建仓库。建议设为 Private。
2. 登录 Railway，New Project → Deploy from GitHub Repo，选择该仓库。
3. 等待 Dockerfile 自动构建。
4. 在 Railway 服务 Settings / Networking 生成 Public Domain。
5. 在 Variables 添加：
   - `SCAN_SECONDS=180`
   - `ENRICH_LIMIT=80`
   - `ALERT_SCORE=72`
   - `RISK_MAX=69`
   - `DB_PATH=/data/alerts.db`
6. 添加 Volume，挂载路径 `/data`，否则容器重建后历史记录可能丢失。
7. 打开生成的 HTTPS 域名，检查状态是否显示“运行中”、合约总数是否大于0。
8. 查看 Railway 当前收费和资源用量。50元/月预算不保证一定足够；设置预算提醒，超预算先暂停服务。

## iPhone添加到主屏幕
1. 用 iPhone Safari 打开部署后的 HTTPS 域名。
2. 点击分享按钮。
3. 选择“添加到主屏幕”并确认。
4. 以后从主屏幕打开。云端扫描不依赖 Safari 是否打开。

## Telegram推送（可选）
1. Telegram 搜索 @BotFather，发送 /newbot，创建机器人并复制 Token。
2. 打开新机器人聊天，发送 /start。
3. 在浏览器访问 `https://api.telegram.org/bot你的TOKEN/getUpdates`，查找 `message.chat.id`。
4. 在 Railway Variables 设置 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`。
5. 重新部署。每个币种同方向推荐默认一小时内最多推送一次。
6. Token 属于密码，不要发给他人，不要提交到 GitHub。

## 可选：大户持仓数据
在币安创建专用 API Key，只开读取/行情权限（若控制台提供），绝对不要启用合约交易、现货交易或提现权限；将 API Key 放入 Railway Variables 的 `BINANCE_API_KEY`。本程序不会使用 API Secret。若不确定权限配置，先不要添加，系统仍可运行。

## 评分逻辑
- 价格动量与连续K线：最多15分
- 成交量放大：最多15分
- 主动买卖力量：最多15分
- 价格/OI组合：最多20分
- 全市场多空账户拥挤：最多10分
- 大户持仓方向（可选）：最多10分
- 资金费率反向拥挤信号：最多5分
- 近期高低点突破：最多10分
- 风险分单独计算：波动率、成交量极端、资金费率极端、关键数据缺失等。

## 交易计划和仓位
计划价格以已收盘15m K线收盘价和ATR计算，不保证当前盘口仍在该区间。建议先模拟观察，不直接追单。若要计算数量：
`下单数量 = (账户权益 × 单笔风险比例) ÷ |入场价 - 止损价|`
还需按合约面值、最小数量步进、手续费、滑点和杠杆规则修正。不要把“激进”理解为提高杠杆；用户未提供账户权益，本程序不擅自生成具体币数。

## 接口与局限
采用 Binance USDⓈ-M Futures 公共 REST API：exchangeInfo、ticker/24hr、premiumIndex、klines、openInterestHist、globalLongShortAccountRatio、takerlongshortRatio，以及可选 topLongShortPositionRatio。API 可能限流或短暂失败；全部K线扫描在币种多时耗时可能超过设定周期，页面显示最近一次扫描时间和错误。公开强平数据不是稳定的全市场历史接口，本版不把未经核实的强平数字作为评分因子。
