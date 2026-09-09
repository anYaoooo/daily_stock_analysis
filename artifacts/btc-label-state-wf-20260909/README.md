# 标签与状态特征多折验证

本地研究产物，2026-09-09。未修改生产交易参数，未保存或部署模型。

## 协议

- 同时保留收益回归和方向分类；基础中性带为 1h/4h/24h 的 20/40/100 bps，分别测试 0.5、1、2 倍。
- 两套数据分别运行 3 组 x 3 折，共 18 次拟合。每组每 horizon 有 504 条 OOF，交易统计按 horizon 抽取非重叠决策点。
- 固定 PatchTST、sequence=8、patch=8、stride=8、d_model=8、heads=2、layers=1、epochs=1、batch=128、seed=7、CPU。
- 固定往返成本 10 bps、额外收益门槛 5 bps、方向概率门槛 0.55；purge=48。只做流程验证，单轮小模型不构成训练收敛或模型有效性证据。
- 每组使用相同特征、回归目标及验证日期；不拟合最终模型、不自动选择中性带。保留逐折指标和逐样本 OOF，未设独立 holdout，不能用于参数选优后的无偏性能声明。

## 多年历史

`long-history.json` 使用主小时线 CSV 与第一步独立 Binance 资金费率 CSV，共 57,644 个有效序列、98 个特征。主数据无 OI/清算列。每折评估 168 个时点，UTC 日期如下：

| 折 | 开始 | 结束 |
| --- | --- | --- |
| 1 | 2020-09-06 15:00 | 2020-09-13 14:00 |
| 2 | 2023-09-04 13:00 | 2023-09-11 12:00 |
| 3 | 2026-09-01 03:00 | 2026-09-08 02:00 |

| 倍数 | 1h 准确率 / 平衡准确率 | 4h 准确率 / 平衡准确率 | 24h 准确率 / 平衡准确率 |
| --- | --- | --- | --- |
| 0.5 | 33.33% / 33.72% | 34.92% / 37.36% | 31.35% / 36.17% |
| 1 | 55.75% / 40.64% | 58.53% / 46.27% | 52.18% / 42.48% |
| 2 | 76.19% / 34.83% | 72.22% / 38.64% | 74.21% / 29.97% |

基础带的训练折多数类基线分别为 58.33%、60.12%、58.93%，均高于模型普通准确率。扩大中性带带来的准确率上升不能解读为方向识别能力提高。所有组的过滤后交易数为零，不构成盈利证据。

## 近期 OI

`recent-oi.json` 复用此前 `btc-retrain-continuous-20260909/enriched.csv`，共 1,938 个有效序列、94 个特征，包含资金费率、OI、OFI，不含清算实测。验证分别为 2026-07-12 至 07-19、08-06 至 08-13、09-01 至 09-08。其历史已被先前实验查看，不是新留出集；部分早期 OI 缺失通过覆盖率显式保留。

2 倍带的 1h 准确率为 87.70%，但预测全部为中性，平衡准确率仅 33.33%，与多数类基线准确率相同。所有组交易数为零。多年样本与近期样本不同，不可直接将指标差异归因于 OI。

## 复现

```powershell
$env:OMP_NUM_THREADS='2'
$env:MKL_NUM_THREADS='2'
python scripts/train_btc_transformer.py --input data/btc_okx_perpetual_1h_training.csv --funding-csv artifacts/btc-history-extension-20260909/binance_btcusdt_perpetual_funding.csv --state-features --neutral-band-multipliers 0.5,1,2 --folds 3 --min-train-samples 5000 --validation-samples 168 --sequence-length 8 --patch-length 8 --stride 8 --d-model 8 --heads 2 --layers 1 --epochs 1 --batch-size 128 --output artifacts/btc-label-state-wf-20260909/long-history.json
python scripts/train_btc_transformer.py --input artifacts/btc-retrain-continuous-20260909/enriched.csv --state-features --neutral-band-multipliers 0.5,1,2 --folds 3 --min-train-samples 500 --validation-samples 168 --sequence-length 8 --patch-length 8 --stride 8 --d-model 8 --heads 2 --layers 1 --epochs 1 --batch-size 128 --output artifacts/btc-label-state-wf-20260909/recent-oi.json
```

## 验证与限制

相关测试 66 项通过；Windows 后端语法门禁、修改文件编译与关键 flake8 检查通过。独立读取两份 JSON 复核：每组回归真值和窗口一致、OOF 时点唯一、训练标签在验证前实现、概率和为 1，OOF 重算 Brier 与汇总一致。

未执行全仓离线测试、在线行情请求、GPU/充分轮数/多 seed 训练、清算实测验证或独立 holdout。JSON 为机器可读诊断，无页面渲染，因此未生成页面截图。专题文档没有对应英文版。回滚仅移除本次增量，不覆盖第一步未提交修改；新状态特征默认为关闭。
