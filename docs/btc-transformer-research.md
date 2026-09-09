# BTC Transformer 研究模块

本模块把 BTC 多模型方案拆成一个离线研究工具：同一份闭合 K 线特征可以分别训练 `PatchTST`、`iTransformer` 或 `fusion`（两个表征拼接），并对收益、波动率、方向和市场状态执行多任务预测。它不会写入交易计划，也不会参与报告方向、仓位、回测成交或真实交易。

## 运行

需要安装可选的 PyTorch 研究依赖（CPU 也可，不会进入默认生产镜像）：

```powershell
pip install -r requirements-ml.txt
python scripts/train_btc_transformer.py --architecture patchtst
python scripts/train_btc_transformer.py --architecture itransformer --output artifacts/btc-itransformer.json
python scripts/train_btc_transformer.py --architecture fusion --input data/btc_5m.csv --bar-hours 0.0833333 --horizons 15m:3,1h:12,4h:48
# 交易成本较高时，可同步扩大方向标签的中性区间，减少噪声交易标签
python scripts/train_btc_transformer.py --architecture fusion --neutral-band-bps 35 --trading-cost-bps 25
# 极端行情较多时可收紧回归目标裁剪范围
python scripts/train_btc_transformer.py --architecture fusion --target-clip-sigma 4
# GPU 机器可显式指定设备；默认仍为 CPU
python scripts/train_btc_transformer.py --architecture fusion --device cuda:0
# 先做短周期筛选，确认类别平衡/损失权重方向后再跑正式 12 折训练
python scripts/train_btc_transformer.py --architecture fusion --device cuda:0 --epochs 3 --folds 2 --d-model 64 --heads 4 --layers 2 --class-weight-power 0.5 --neutral-band-bps-by-horizon 1h:20,4h:40,24h:100 --output artifacts/btc-fusion-screen.json
# 使用最新 CSV 做 cutoff 后样本外在线式验证；默认评估三种架构
python scripts/validate_btc_transformer_online.py --epochs 30 --output artifacts/btc-transformer-online-validation.json
# 为不同预测跨度设置不同中性区间（基点）
python scripts/train_btc_transformer.py --architecture fusion --neutral-band-bps-by-horizon 1h:20,4h:40,24h:100
# OKX 小时 K 线 + Binance 永续资金费率；事件时间后 1 小时才可用，不覆盖 OKX 字段
python scripts/train_btc_transformer.py --architecture fusion `
  --input data/btc_okx_perpetual_1h_training.csv `
  --funding-csv artifacts/btc-history-extension-20260909/binance_btcusdt_perpetual_funding.csv
# 启用多尺度状态特征（波动率、OI、资金费率、清算覆盖/年龄）
python scripts/train_btc_transformer.py --architecture fusion --state-features
# 固定模型容量、随机种子和交易阈值，对照多组中性带；只做 walk-forward 评估，不拟合最新模型
python scripts/train_btc_transformer.py --neutral-band-multipliers 0.5,1,2 --folds 6 --min-train-samples 5000
```

默认参数是 `sequence_length=256`、`patch_length=16`、`stride=8`、`d_model=128`、`8` 个 attention heads、`3` 层 encoder、`30` 个 epoch、`12` 个 walk-forward 折、每折 `168` 个验证样本和至少 `5000` 个训练样本。提高首折训练下限是为了避免极小训练集和大 batch 形成没有代表性的评估；这些参数仍面向可重复的离线评估，不代表生产资源配置。

JSON 结果会在 `training_config` 中记录本次实际使用的序列长度、模型规模、训练轮数、折数、purge 参数、设备、交易过滤参数和每个 horizon 的中性区间。可用 `--neutral-band-bps-by-horizon` 覆盖默认的 `1h:20,4h:40,24h:100`；未列出的 horizon 使用 `--neutral-band-bps`。

训练默认启用方向和 regime 的逆频率类别权重（可用 `--no-class-weighted-loss` 关闭），但 V6 默认使用平方根逆频率，避免少数类过补偿；可用 `--class-weight-power` 调整幂次（`0` 等价于无权重，`1` 为完整逆频率）。加权训练后的方向 logits 在评估、交易过滤和最新预测前会按类别权重做先验校正，避免把加权目标的类别偏置误当成自然概率。默认短周期中性区间为 `1h:20bps`、`4h:40bps`、`24h:100bps`，仍可用 `--neutral-band-bps-by-horizon` 覆盖；这些阈值高于默认成本缓冲，但不会让 1h/4h 绝大多数样本都落入中性类。默认多任务损失权重为收益 `1.0`、波动率 `0.3`、方向 `1.0`、regime `0.0`。也可通过 `--return-loss-weight`、`--volatility-loss-weight`、`--direction-loss-weight` 和 `--regime-loss-weight` 做短实验调节；regime head 默认仍只输出诊断，不反向干扰共享表示。收益和波动率目标使用训练折内第 90 百分位绝对值做稳健尺度，超出 `--target-clip-sigma`（默认 5）时裁剪；评估和最新预测会还原到原始 log-return/volatility 单位，避免极端行情把回归头推到不可信的数值。收益-方向一致性约束默认关闭（`--direction-consistency-weight 0`），长周期数据可按实验结果再开启。训练窗口会随机打乱以改善优化，但验证仍保持时间顺序。每个验证 horizon 还会输出多数类方向基线、balanced accuracy、macro-F1、方向 Brier 分数、标签/预测类别分布、收益预测的 Pearson/Spearman IC，以及加入往返成本和最小收益缓冲后的交易统计（信号率、净收益、胜率、profit factor、最大回撤）。交易统计按 horizon 的 bar 数抽取非重叠决策点，避免 4h/24h 的重叠未来窗口被当作独立交易；当前验证折只使用更早验证折拟合的温度校准概率，最新预测才使用全部历史 OOF 折校准。IC 仅用于判断排序/强弱信息，不代表可交易收益。最新预测中的 `trade_signal` 只有在方向置信度、预期收益超过成本缓冲、以及收益回归与方向分类一致时才会给出 `long` 或 `short`，否则为 `hold` 并记录原因。

## 组件

- `features.py`：从 OHLCV 及已对齐的 funding、OI、清算、订单簿、标记价、成交价和跨资产列生成因子；兼容 `funding_rates` 等交易所别名。Binance 资金费率通过 `feature_funding_rate_binance` 保留独立来源，稀疏外部字段使用因果前向填充并附加 `*_missing` 掩码，只使用当前及过去闭合 bar。
- `features.py` 的 `state_features` 会生成 1/4/24/168 小时的实现波动、下行波动、趋势效率，以及 OI 变化/去杠杆代理、资金费率 z-score、清算不平衡、覆盖率和数据年龄；清算流不前向填充，OI/资金费率超过年龄上限即失效。
- `dataset.py`：将 `feature_*` 组织为 `(batch, sequence, features)`，标签包含 `15m/1h/4h` 收益、波动率、三分类方向和四分类 regime。
- `models.py`：提供按变量独立编码时间 patch 的 PatchTST、变量 token 形式的 iTransformer 和 representation fusion；backbone 使用可学习 token pooling 保留关键时间片/变量，每个 horizon 共享多任务 head。
- `trainer.py`：每个 walk-forward fold 独立拟合 scaler，保留 purge gap，最后才用全量历史拟合最新模型。输出折外误差和最新预测。
- `research.py`：`run_label_sweep` 在相同回归标签、特征、容量、阈值和不重叠验证窗口下比较多组中性带；每个 horizon 输出逐折标签分布、回归 MAE、分类 Brier/准确率、IC 和成本后交易统计。

方向概率在输出前使用 softmax；加权训练先做类别先验校正，再用验证折 logits 做温度校准并记录温度。`ensemble_forecasts` 是独立的组合工具，调用方应传入分别训练的 PatchTST、iTransformer、LightGBM 预测，且只对已校准、实际存在的模型归一化加权；不能把不同 horizon 当作模型直接平均。

## 数据与防泄漏

`--state-features` 默认关闭，保持旧实验入口兼容；开启时保留输入中存在的通道，不再根据整段历史是否为常量决定通道是否存在。状态窗口按 `bar_hours` 换算成 bar 数（四舍五入，至少一根），1/4/24/168h 用于波动和趋势，4/24/168h 用于衍生品统计。新增选项仅属于离线 CLI/Python 配置，不引入环境变量。

启用状态特征后，原始 OI 和资金费率通道与状态通道共用时效规则：OI 最多前向保留 2 小时，资金费率最多 9 小时；清算列必须是每 bar 的非负区间流量，零表示已观测无清算，空值表示未观测，绝不重复填充清算事件。已有预填充 CSV 无法反推出真实事件年龄，调用方必须在输入中正确保留缺失和可用时间。完整滚动统计需要整个窗口有效，缺失统计以零值配合覆盖率区分。OI 收缩与价格变化交互仅是去杠杆代理，不代表实际清算；缺少清算列时不会生成实测清算特征。

`--neutral-band-multipliers 0.5,1,2` 分别把各 horizon 的基础中性带乘以对应倍数。收益回归始终保留未来 log-return，分类为低于负带的下跌、高于正带的上涨和包含两个边界的中性；报告在 `label_definition` 中记录单位和阈值。该模式不能与 `--research` 同时使用，至少需要两折可用数据，每组重新训练相同规模模型，但不拟合最新模型、不自动选择最优参数。回归标签虽相同，多任务共享表示会因分类标签变化而产生不同的回归预测。

walk-forward 验证块互不重叠，并额外保留 purge 间隔，保证前折标签在用于下一折温度校准前已经实现。可用历史不足时实际折数会少于请求值，具体日期与样本数见 `walk_forward.folds`，逐折指标见 `fold_evaluations`；OOF 概率与 Brier 均使用此前验证折拟合的温度。中性带对照属于开发集比较，不能把比较后选中的同一批 OOF 数据作为独立测试证据。扩大容量或调整交易阈值前，应先完成充分训练、多 seed 稳定性和独立留出集验证。

特征按配置的 `bar_hours` 补齐缺失时点，缺口处不插值行情；跨缺口的未来标签无效。序列在原始时间轴上构造，仅保留特征完整、有限且时间连续的窗口，并在窗口末点要求有效标签；不会先删除缺失行再拼接窗口。消融实验保留全特征集共同的无效行，因此移除一个特征不会改变可用决策时点。最新窗口缺失时返回 `data_quality=insufficient` 和原因，不退回旧窗口冒充最新预测。这可能减少训练样本数，并使旧实验指标无法直接比较，应重新运行固定协议评估。

`backfill_btc_history.py` 的价格回填（包括 `--force`）会在写入事务内保留同一行情身份、周期和开盘时间下已有的 `funding_rates` 与 `funding_complete`；新 K 线仍保持资金费率不完整标记。完整的资金费率刷新仍可更正旧事件或确认某小时无事件。同步内容指纹按实际合并后的记录计算，CSV 导出与缓存读取使用相同保留结果。

CSV 必须包含 `date/open/high/low/close/volume`。衍生品字段可使用 `funding_rate` 或 OKX 导出的 `funding_rates` 等别名。如果 DataFrame 的 `attrs["fetched_at"]` 存在，未完成的最后一根 bar 会被剔除。特征和标签在序列化前分开命名，随机切分被禁止；验证起点前的 purge 长度默认覆盖最长 horizon（5 分钟数据为 48 根）。

该模块仍是 research/shadow 产物。交易统计是成本感知的离线诊断，不等同于可交易回测；只有在固定训练区间、测试区间、手续费、滑点、换手、基准策略和校准流程下完成独立比较后，才可讨论接入现有 shadow forecast。当前版本没有自动保存权重或下单能力。

## TimesFM BTC 微调

TimesFM 2.5 的独立微调入口为 `scripts/train_timesfm_btc.py`。它默认冻结 200M 参数主干，仅训练输出投影层，使用 BTC 小时线、严格时间切分和 purge，结果写入 `artifacts/`，不会写数据库或参与交易决策：

```powershell
python scripts/train_timesfm_btc.py --trainable-scope projection --epochs 3 --device cpu
```

`--trainable-scope head` 会同时训练 point 与 quantile 输出层；`--trainable-scope all` 才会更新整个 TimesFM 主干，显存和耗时显著增加。该训练器使用相对价格 Huber loss，输出验证集方向命中率和价格 MAE；它不是官方 TimesFM Trainer，正式使用前仍需按市场、标的和固定样本外区间独立回测。

`validate_btc_transformer_online.py` 会将最新闭合小时前 `--holdout-hours`（默认 24 小时）作为 cutoff，只用 cutoff 及之前可见的数据训练，再将 cutoff 后已经实现的 1/4/24 小时行情作为样本外结果。它不把未来标签混入训练，也不连接现有交易决策链路；运行前应先用 `scripts/backfill_btc_history.py --export-csv` 刷新 CSV。
