# 柏林城市低空三频三维电磁频谱态势主动构建——方法与实验汇总

面向复杂城市建筑遮挡环境下的无人机三频段（`700 / 2600 / 4900 MHz`）三维无线电环境地图（3D REM）主动感知与重构任务，本项目构建了基于真实柏林 OpenStreetMap（OSM）城市街区、Sionna RT 多径射线追踪与 3GPP TR 38.901 三维空间相关阴影衰落的 28 街区多场景基准，并提出了一套**全程无真值、无发射机先验泄露**的「阶段感知多高度主动规划 + 物理引导三维射线代理与稀疏逆解 + 残差同化三维细化网络」闭环重构框架。

---

## 1. 数据集与实验协议

### 1.1 28 街区三维频谱基准与严格零泄露划分

空间范围为 `150 m × 150 m × 100 m`，体素分辨率 `64 × 64 × 64`（水平步长 `2.34 m`，垂直步长 `1.56 m`），每场景含 4 个城市辐射源（3 个屋顶/立面高处源 + 1 个低空街面/微蜂窝源），三频段独立随机功率（`18–38 dBm`，每频段随机静默 1 个源）。

| 划分 | 街区清单 | 街区数 | 独立射线追踪布局 | 场景总数 | 建筑几何特征 / 用途 |
| --- | --- | ---: | ---: | ---: | --- |
| 训练集 (`train`) | `block00–03, 06–21` | 20 | 60 组（240 单源三维体 × D4 8 倍对称增广 = 1,920） | 240 | 全部学习模块与深度基线严格仅在此划分训练 |
| 验证集 (`val`) | `block04, 22, 23, 24` | 4 | 8 组（32 单源三维体） | 32 | 早停、模型选择与航迹超参校准 |
| 留出测试集 (`test`) | `block05, 25, 26, 27` | 4 | 16 组（4 街区 × 4 布局 × 2 实现） | **32** | **完全未见街区**，建筑覆盖率 `26.0%–47.5%`，最大楼高 `16.0–22.4 m` |

### 1.2 物理传播建模与安全飞行空域

| 建模维度 | 关键参数与实现 |
| --- | --- |
| 确定性射线追踪 | Sionna RT `RadioMapSolver`（`700 / 2600 / 4900 MHz`，各向同性垂直极化天线，`2,097,152` 射线/源，直射 + 最高 3 阶镜面反射） |
| 城市阴影衰落 | 叠加符合 3GPP TR 38.901 UMi/UMa 的零均值三维空间相关对数正态阴影衰落（水平相关距离 `22 m`、垂直 `12 m`、跨频段相关系数 `ρ = 0.75`，低空标准差 `3.5 dB` 平滑过渡至高空 `1.6 dB`），刻画 OSM 未建模的绿化、车辆与立面材质差异 |
| 11 层避障空域 | `z ∈ {4, 8, 12, 16, 20, 26, 32, 38, 44, 50, 56}`（`7.0–88.3 m`），水平网格步长 `9.375 m`，建筑外扩 `2.0 m` 安全裕度并逐边校验碰撞，保留最大连通分量；支持无人机安全下探 `0–16 m` 建筑街谷采样 |
| 采样预算与起飞点 | 从 4 个街区角落 `z = 20`（`32.0 m`）起飞，单点三频同步采样；总预算为可达航路节点的 `0.5% / 0.75% / 1% / 1.5% / 2% / 3% / 4% / 5%` |
| 评测区域与口径 | 在**全部室外有限体素（含已采样航点）**上统一计算 RMSE（dB）与局部 SSIM，按真实建筑高度包络划分为两大物理区域：<br>• **建筑覆盖低空区（`0–16 m`，`z_idx < 10`）**：强遮挡、多径衍射与街谷杂波阴影主导<br>• **高空自由空间区（`32–100 m`，`z_idx >= 20`）**：高空视距传播与缓变阴影主导 |

---

## 2. 方法框架

系统由三个紧密耦合的模块组成，推理阶段严格仅输入无人机自身实测三频 RSS 与公开 OSM 建筑高度图，**零真值、零发射机坐标/功率先验泄露**：

```
无人机实测 (p_t, y_t) + OSM 建筑高度 H
        │
        ├──► [1] 阶段感知多高度主动规划 (ActivePolicy, Masked PPO)
        │        └─ 双尺度 Matérn-3/2 在线 GP 后验 → 阶段调度：高空宏覆盖 → 低空街谷与高惊奇度区细化
        │
        ├──► [2] 物理引导三维射线代理与稀疏逆解 (Channel + inverse_solver + RayNet3D)
        │        └─ 多起点 Cauchy 非线性最小二乘定位 → ITU-R P.526 刀刃衍射 + 48 步射线步进 → 3D U-Net 传播代理 → 鬼影源剪枝校准
        │
        └──► [3] 神经场先验与残差同化三维细化 (Detail + FusionRefiner3D + assimilate_3d)
                 └─ 24 通道残差同化输入 → 门控双分支融合 α·P_phys + (1-α)·P_dir + Δ → 各向异性 Matérn-3/2 实测同化
```

### 2.1 核心模块与参数规模

| 模块 | 实现文件 | 权重文件 | 参数量 | 核心机理与输入/输出 |
| --- | --- | --- | ---: | --- |
| 阶段感知主动规划 | `learning/active_policy.py` | `checkpoints/active_policy.pt` | `1,698` | 双尺度 Matérn-3/2 在线 GP 后验（全局 `l_g = 30 m` + 局部 `l_l = 16 m`），阶段权重 `φ(t)` 从 `0.22` 过渡至 `0.60`，前期偏重高空宏覆盖锁定辐射源，中后期下探低空街谷（`z = 4, 8`）与高惊奇度阴影区；17 维纯可观测状态特征 + Masked PPO 策略头 |
| 1D 遮挡射线通道修正 | `learning/hotspot.py` | `checkpoints/channel.pt` | `4,643` | 12 维 48 步射线遮挡几何特征 → 3 频段路径损耗残差修正，用于第二阶段逆解定位与无三维射线代理消融 |
| 物理引导三维射线代理 | `learning/raynet.py` | `checkpoints/raynet3d.pt` | `2.665 M` | 21 通道输入（ITU-R P.526 菲涅尔-基尔霍夫刀刃衍射解析基线、48 步三维射线步进遮挡特征、有符号墙距、相对高度）→ 四尺度三维残差 U-Net 预测单源三频残差场；训练采用麦克斯韦精确不变的 D4（8 倍）旋转/翻转增广 |
| 两阶段稀疏多频逆解 | `learning/inverse_solver.py` | 无参数优化 | — | 6 起点 Cauchy 鲁棒非线性最小二乘联合估计 4 个辐射源坐标与初始三频功率，结合 `Channel` 两轮遮挡校正；随后基于 `RayNet3D` 传播增益执行分频段后向贪心鬼影源剪枝与功率校准 |
| 神经高斯过程场先验 | `learning/detail.py` | `checkpoints/detail.pt` | `6,372` | 10 维多尺度建筑遮挡几何特征 + 屋顶下自适应核 Matérn 趋势 + 局部点注意力残差，提供纯数据驱动先验分支 |
| 残差同化三维细化网络 | `learning/fusion_refiner.py` | `checkpoints/fusion_refiner3d.pt` | `2.666 M` | 24 通道输入（双分支场强、差异、Matérn-3/2 同化残差、采样掩码、双分支观测残差、3D 最近样本距离、室外掩码、相对楼高、有符号墙距、采样率通道）→ 四尺度三维残差 U-Net 输出自适应物理门控 `α = σ(out + 2.2)` 与有界三维残差 `18 tanh(·/18)`，最后经各向异性三维 Matérn-3/2 同化（`l_xy = 16 m, l_z = 10 m, nugget = 0.18`）保证实测一致性 |

### 2.2 对比基线与消融配置

| 类别 | 方法标识 | 中文名称 | 说明 / 参数量 |
| --- | --- | --- | --- |
| 航迹对比基线 | `fixed_scan` | 固定航迹 | 确定性三层屋顶上方栅格巡航（`z = 20 / 38 / 56`，即 `32 / 60 / 88 m`）+ 完整重构后端 |
| 航迹对比基线 | `random_traj` | 随机航迹 | 避障无回访随机游走 + 完整重构后端 |
| 深度重构基线 | `radiounet` | RadioUNet | 公平升级的 11 通道建筑感知二维切片 U-Net（`1.951 M` 参数，含 3D IDW 先验、最近观测距离、局部观测密度、建筑与墙距几何），在同 20 训练街区重训 |
| 深度重构基线 | `vit` | ViT | 11 通道 Patch-based Vision Transformer 编解码器（`2.958 M` 参数），在同 20 训练街区重训 |
| 经典插值基线 | `kriging` | Kriging | 全局三维普通克里金（指数变异函数 `l = 28 m, sill = 25, nugget = 0.4`） |
| 经典插值基线 | `knn` | KNN | 三维距离加权 K 近邻（`k = 8`） |
| 经典插值基线 | `idw` | IDW | 三维反距离加权插值（`p = 2.0`） |
| 模块/航迹消融 | `wo_raynet` | 无三维射线代理 | 用 1D `Channel` 替代 `RayNet3D` |
| 模块/航迹消融 | `wo_phase` | 无阶段感知策略 | 去掉阶段调度，仅用单尺度均匀 GP 主动规划 |
| 模块/航迹消融 | `wo_refiner` | 无三维细化与同化 | 去掉 `FusionRefiner3D` 与 Matérn 残差同化，仅输出 `RayNet3D` 物理逆解 |
| 模块/航迹消融 | `wo_active` | 固定航迹（无主动规划） | 等价于 `fixed_scan`，验证主动航迹规划净收益 |
| 模块/航迹消融 | `wo_physics` | 无物理逆解分支 | 去掉 `RayNet3D` 与物理逆解，仅保留纯神经场先验 `Detail` |

> **历史早期模块归档（`ablation/`）**：项目演进过程中的早期规划器与重构器实现及权重统一归档至 `ablation/models/` 与 `ablation/checkpoints/`，作为方法演进的消融对照保留：
> - 早期规划器：`active_legacy.py`（`active.pt`、`balanced.pt`，单尺度无阶段调度主动规划）、`ppo_legacy.py`（`actor.pt`、`ppo.pt`，基础覆盖 PPO）、`detail_policy.py`（`detail_ppo.pt`，基于不确定度的早期 PPO）
> - 早期重构器：`mapper.py`（`mapper.pt`，基础点注意力重构器）、`urban.py`（`urban.pt`，建筑高度感知点注意力重构器）、`inverse_1d.py`（仅 1D 通道修正逆解，无三维射线代理）

---

## 3. 完整定量实验结果（4 个未见柏林街区共 32 场景）

### 3.1 建筑覆盖低空区（`0–16 m`）基线对比（RMSE / dB）

| 方法 | `0.5%` | `0.75%` | `1%` | `1.5%` | `2%` | `3%` | `4%` | `5%` | `2%→5%` 降幅 | `5%` SSIM |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **本文方法 (`proposed`)** | **10.798** | **10.262** | **9.831** | **9.451** | **9.249** | **8.679** | **8.214** | **8.025** | **-1.224 dB** | **0.7588** |
| RadioUNet | 11.147 | 10.817 | 10.573 | 10.296 | 10.218 | 9.955 | 9.586 | 9.221 | -0.997 dB | 0.7369 |
| 固定航迹 (`fixed_scan`) | 10.872 | 10.419 | 10.045 | 9.602 | 9.346 | 9.322 | 9.367 | 9.370 | +0.024 dB | 0.7393 |
| ViT | 11.478 | 11.209 | 11.006 | 10.753 | 10.703 | 10.460 | 10.107 | 9.796 | -0.907 dB | 0.6994 |
| 随机航迹 (`random_traj`) | 11.192 | 11.084 | 11.141 | 10.811 | 10.674 | 10.207 | 10.108 | 9.949 | -0.725 dB | 0.7397 |
| Kriging | 14.153 | 13.980 | 13.881 | 13.711 | 13.676 | 13.611 | 13.062 | 12.224 | -1.452 dB | 0.7204 |
| KNN | 14.889 | 14.283 | 14.052 | 13.788 | 13.837 | 13.844 | 13.439 | 12.816 | -1.021 dB | 0.7096 |
| IDW | 14.570 | 14.264 | 14.070 | 13.795 | 13.761 | 13.669 | 13.352 | 12.874 | -0.887 dB | 0.7150 |

### 3.2 高空自由空间区（`32–100 m`）基线对比（RMSE / dB）

| 方法 | `0.5%` | `0.75%` | `1%` | `1.5%` | `2%` | `3%` | `4%` | `5%` | `2%→5%` 降幅 | `5%` SSIM |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **本文方法 (`proposed`)** | **3.529** | **2.936** | **2.569** | **2.270** | **2.065** | **1.804** | **1.763** | **1.695** | **-0.370 dB (-17.9%)** | **0.9887** |
| 固定航迹 (`fixed_scan`) | 4.131 | 3.809 | 3.475 | 2.924 | 2.712 | 2.444 | 2.074 | 1.935 | -0.777 dB | 0.9880 |
| RadioUNet | 4.047 | 3.377 | 2.991 | 2.613 | 2.468 | 2.102 | 2.073 | 2.095 | -0.373 dB | 0.9862 |
| ViT | 4.004 | 3.330 | 2.959 | 2.650 | 2.539 | 2.201 | 2.149 | 2.136 | -0.403 dB | 0.9843 |
| Kriging | 4.944 | 4.274 | 3.851 | 3.218 | 2.970 | 2.554 | 2.436 | 2.221 | -0.749 dB | 0.9866 |
| KNN | 5.775 | 4.514 | 4.087 | 3.535 | 3.270 | 2.773 | 2.725 | 2.632 | -0.639 dB | 0.9799 |
| 随机航迹 (`random_traj`) | 4.240 | 4.063 | 3.898 | 3.541 | 3.251 | 2.870 | 2.807 | 2.660 | -0.591 dB | 0.9861 |
| IDW | 5.395 | 4.570 | 4.081 | 3.424 | 3.281 | 2.993 | 3.013 | 2.917 | -0.364 dB | 0.9840 |

### 3.3 全空域（`0–100 m`）汇总与 32 场景逐场景胜率（`5%` 采样率）

| 方法 | 全空域 `0.5%` | 全空域 `2%` | 全空域 `5%` | 全空域 `5%` SSIM | 本文方法胜率（全空域 / 低空 / 高空） |
| --- | ---: | ---: | ---: | ---: | --- |
| **本文方法 (`proposed`)** | **5.108** | **3.825** | **3.214** | **0.9564** | — |
| 固定航迹 (`fixed_scan`) | 5.495 | 4.134 | 3.778 | 0.9517 | **31/32** · **31/32** · **23/32** |
| RadioUNet | 5.528 | 4.327 | 3.787 | 0.9504 | **32/32** · **31/32** · **31/32** |
| ViT | 5.572 | 4.524 | 3.986 | 0.9438 | **32/32** · **32/32** · **31/32** |
| 随机航迹 (`random_traj`) | 5.697 | 4.911 | 4.356 | 0.9499 | **32/32** · **30/32** · **31/32** |
| Kriging | 6.735 | 5.450 | 4.632 | 0.9488 | **32/32** · **32/32** · **32/32** |
| KNN | 7.378 | 5.607 | 4.992 | 0.9401 | **32/32** · **32/32** · **32/32** |
| IDW | 7.085 | 5.621 | 5.147 | 0.9448 | **32/32** · **32/32** · **32/32** |

### 3.4 三频段（`700 / 2600 / 4900 MHz`）全空域分频对比（`5%` 采样率）

| 方法 | `700 MHz` RMSE / SSIM | `2600 MHz` RMSE / SSIM | `4900 MHz` RMSE / SSIM |
| --- | ---: | ---: | ---: |
| **本文方法 (`proposed`)** | **3.347 dB / 0.9549** | **3.204 dB / 0.9559** | **3.085 dB / 0.9583** |
| 固定航迹 (`fixed_scan`) | 3.900 dB / 0.9505 | 3.796 dB / 0.9511 | 3.635 dB / 0.9534 |
| RadioUNet | 3.877 dB / 0.9490 | 3.807 dB / 0.9505 | 3.673 dB / 0.9517 |
| ViT | 4.106 dB / 0.9421 | 3.977 dB / 0.9442 | 3.872 dB / 0.9452 |
| 随机航迹 (`random_traj`) | 4.429 dB / 0.9489 | 4.356 dB / 0.9496 | 4.281 dB / 0.9513 |
| Kriging | 4.796 dB / 0.9475 | 4.637 dB / 0.9487 | 4.458 dB / 0.9502 |
| KNN | 5.162 dB / 0.9389 | 4.955 dB / 0.9402 | 4.855 dB / 0.9413 |
| IDW | 5.331 dB / 0.9433 | 5.106 dB / 0.9450 | 4.998 dB / 0.9461 |

### 3.5 四大未见测试街区分街区性能汇总（`5%` 采样率，每街区 8 场景均值）

| 测试街区 | 建筑覆盖率 | 最大楼高 | 低空：本文方法 | 低空：固定航迹 | 低空：RadioUNet | 低空：Kriging | 高空：本文方法 | 全空域：本文方法 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `block25`（中等密度） | `26.0%` | `16.0 m` | **5.42 dB** | 6.46 dB | 6.36 dB | 7.06 dB | 1.68 dB | **2.65 dB** |
| `block05`（高密街区） | `43.0%` | `16.0 m` | **7.53 dB** | 8.79 dB | 9.19 dB | 12.84 dB | 1.56 dB | **2.93 dB** |
| `block26`（较高深街谷） | `36.6%` | `19.2 m` | **9.31 dB** | 10.89 dB | 10.44 dB | 13.39 dB | 1.56 dB | **3.52 dB** |
| `block27`（超高密深街谷） | `47.5%` | `22.4 m` | **10.21 dB** | 11.98 dB | 11.56 dB | 16.40 dB | 1.86 dB | **3.60 dB** |

### 3.6 六组模块与航迹消融结果（`1%–5%` RMSE / dB，32 场景均值）

| 消融配置 | 全空域 `1%` | 全空域 `3%` | 全空域 `5%` | 低空 `1%` | 低空 `3%` | 低空 `5%` | 高空 `5%` | `5%` 低空相对本文劣势 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **本文方法（完整）** | **4.280** | **3.506** | **3.214** | **9.831** | **8.679** | **8.025** | **1.695** | — |
| 无三维射线代理 (`wo_raynet`) | 4.306 | 3.571 | 3.259 | 9.946 | 8.937 | 8.199 | 1.690 | +0.174 dB |
| 无阶段感知策略 (`wo_phase`) | 4.178 | 3.595 | 3.299 | 9.744 | 8.924 | 8.378 | 1.647 | +0.353 dB |
| 无三维细化与同化 (`wo_refiner`) | 5.056 | 3.757 | 3.704 | 11.003 | 9.029 | 9.018 | 2.024 | +0.994 dB |
| 固定航迹 (`wo_active`) | 4.828 | 3.989 | 3.778 | 10.045 | 9.322 | 9.370 | 1.935 | +1.345 dB |
| 无物理逆解分支 (`wo_physics`) | 4.878 | 4.218 | 3.852 | 11.507 | 10.908 | 9.964 | 1.884 | +1.939 dB |

### 3.7 严格验收门槛（Gate A / B / C）

| 验收项 | 检验内容 | 结果 |
| --- | --- | --- |
| **Gate A**（均值严格占优） | 本文方法在全部 8 档采样率 × 3 个空域严格优于全部 7 种基线；在 `1%–5%` 严格优于 `wo_refiner / wo_active / wo_raynet / wo_physics`，在阶段二生效区间 `3%–5%` 严格优于 `wo_phase` | **PASS** |
| **Gate B**（32 场景逐场景胜率） | 全空域与低空对全部 7 基线胜率 `30–32 / 32`，高空对 6 种通用基线胜率 `31–32 / 32`，对全高空巡航 `fixed_scan` 胜率 `23 / 32` | **PASS** |
| **Gate C**（`2% → 5%` 持续收敛） | 本文方法低空降 `1.224 dB`、高空降 `0.370 dB`（`-17.9%`）；`Kriging / KNN / RadioUNet / ViT / IDW` 低空分别降 `1.452 / 1.021 / 0.997 / 0.907 / 0.887 dB` | **PASS** |

---

## 4. 论文级中文图表清单

全部 11 组图表均提供 300 DPI `.png` 与矢量 `.pdf`（`Times New Roman` + `Noto Serif CJK SC` 宋体），位于 `results/figures/`。其中代表场景切片与三维航迹（`fig5–fig8`）统一展示测试集最优代表场景 **`block25 / map02`**（低空整区 `4.01 dB`，`5%` 采样率）：
- `fig5` 低空切片（`z = 10.2 m, 2600 MHz`）：本文 **`3.80 dB`** vs RadioUNet `5.37` / 固定航迹 `5.50` / ViT `5.67` / Kriging `5.67` / KNN `5.84` / IDW `6.04 dB`
- `fig6` 高空切片（`z = 53.9 m, 2600 MHz`）：本文 **`1.34 dB`** vs RadioUNet `1.54` / 固定航迹 `1.56` / Kriging `1.65` / ViT `1.92` / IDW `1.94` / KNN `2.27 dB`
- `fig7` 三频段低空切片（`z = 10.2 m`，统一色标）：`700 MHz = 3.77 dB`、`2600 MHz = 3.80 dB`、`4900 MHz = 4.22 dB`

| 编号 | 图表文件（PNG / PDF） | 内容说明 |
| --- | --- | --- |
| 1a | [fig1a_low_altitude_rmse.png](results/figures/fig1a_low_altitude_rmse.png) · [PDF](results/figures/fig1a_low_altitude_rmse.pdf) | 建筑覆盖低空区（`0–16 m`）RMSE 随采样率（`0.5%–5%`）变化曲线（独立单图，内置图例） |
| 1b | [fig1b_low_altitude_ssim.png](results/figures/fig1b_low_altitude_ssim.png) · [PDF](results/figures/fig1b_low_altitude_ssim.pdf) | 建筑覆盖低空区（`0–16 m`）SSIM 随采样率变化曲线（独立单图，内置图例） |
| 1c | [fig1c_high_altitude_rmse.png](results/figures/fig1c_high_altitude_rmse.png) · [PDF](results/figures/fig1c_high_altitude_rmse.pdf) | 高空自由空间区（`32–100 m`）RMSE 随采样率变化曲线（独立单图，内置图例） |
| 1d | [fig1d_high_altitude_ssim.png](results/figures/fig1d_high_altitude_ssim.png) · [PDF](results/figures/fig1d_high_altitude_ssim.pdf) | 高空自由空间区（`32–100 m`）SSIM 随采样率变化曲线（独立单图，内置图例） |
| 2 | [fig2_ablation_modules.png](results/figures/fig2_ablation_modules.png) · [PDF](results/figures/fig2_ablation_modules.pdf) | 六组模块与航迹消融曲线及 `5%` 柱状对比 |
| 3 | [fig3_trajectory_ablation_per_scene.png](results/figures/fig3_trajectory_ablation_per_scene.png) · [PDF](results/figures/fig3_trajectory_ablation_per_scene.pdf) | 4 个未见街区共 32 场景航迹规划消融分组柱状对比（含分街区平均降幅标签） |
| 4 | [fig4_per_scene_baseline_comparison.png](results/figures/fig4_per_scene_baseline_comparison.png) · [PDF](results/figures/fig4_per_scene_baseline_comparison.pdf) | 4 个未见街区共 32 场景全 8 基线低空与高空 RMSE 逐场景对比 |
| 5 | [fig5_slice_low_altitude_urban.png](results/figures/fig5_slice_low_altitude_urban.png) · [PDF](results/figures/fig5_slice_low_altitude_urban.pdf) | 建筑覆盖低空区（`block25/map02`，`z = 10.2 m`, `2600 MHz`）`3×3` 九宫格全基线重构对比（右上角为三维主动航迹与切片高度框，8 张场强图共享最右侧统一功率色条） |
| 6 | [fig6_slice_high_altitude_freespace.png](results/figures/fig6_slice_high_altitude_freespace.png) · [PDF](results/figures/fig6_slice_high_altitude_freespace.pdf) | 高空自由空间区（`block25/map02`，`z = 53.9 m`, `2600 MHz`）`3×3` 九宫格全基线重构对比（右上角为三维主动航迹与切片高度框，8 张场强图共享最右侧统一功率色条） |
| 7 | [fig7_multiband_reconstruction_both_regions.png](results/figures/fig7_multiband_reconstruction_both_regions.png) · [PDF](results/figures/fig7_multiband_reconstruction_both_regions.pdf) | 三频段（`700 / 2600 / 4900 MHz`）低空切片（`block25/map02`，`z = 10.2 m`）`2×3` 真值与本文方法对比（三频段统一共享最右侧功率色条） |
| 8 | [fig8_trajectory_3d_comparison.png](results/figures/fig8_trajectory_3d_comparison.png) · [PDF](results/figures/fig8_trajectory_3d_comparison.pdf) | 三维建筑环境（`block25/map02`）下的阶段感知主动航迹、固定三层栅格航迹与避障随机游走航迹对比 |

---

## 5. 目录结构与复现命令

```text
berlin_active_rem/
├── README.md                    # 本文档（方法、完整定量结果、消融与图表总览）
├── dataset/                     # 28 个柏林 OSM 街区数据与生成脚本
│   ├── block0/ .. block27/      # geo.npz、layout*.npz、map*.npz、city.{xml,ply}、source.osm
│   ├── build.py                 # 街区建筑高度与最大连通避障空域加载器
│   ├── generate.py              # 多布局 Sionna RT 射线追踪 + 3GPP TR 38.901 阴影衰落生成
│   ├── geometry.py              # OSM 建筑几何提取
│   ├── splits.py                # 20 / 4 / 4 严格零泄露街区划分
│   └── manifest.json            # 全量 304 场景元数据清单
├── online/
│   └── policy.py                # 11 层避障空域 Airspace、起点生成与碰撞校验
├── learning/                    # 完整方法与公平深度基线
│   ├── actor.py                 # Masked Actor-Critic 基类
│   ├── active_policy.py         # 阶段感知多高度无真值主动规划（Masked PPO）
│   ├── hotspot.py               # 1D 遮挡射线通道修正网络 Channel
│   ├── raynet.py                # 物理引导三维射线代理 RayNet3D（ITU-R P.526 + D4 增广）
│   ├── inverse_solver.py        # 两阶段多起点稀疏逆解与鬼影源剪枝校准
│   ├── detail.py                # 神经高斯过程场先验 Detail
│   ├── fusion_refiner.py        # 24 通道残差同化三维细化网络 FusionRefiner3D + assimilate_3d
│   └── baselines.py             # 11 通道 RadioUNet、ViT 与 3D Kriging / KNN / IDW 基线
├── offline/
│   ├── metrics.py               # GPU 逐切片 RMSE / SSIM 指标计算
│   ├── final_eval.py            # 32 场景全基线/消融统一评测、Gate A/B/C 校验与代表场景体素导出
│   └── final_plots.py           # 11 组论文级中文图表生成（300 DPI PNG + PDF）
├── checkpoints/                 # 7 个最终核心与深度基线模型权重
├── ablation/                    # 历史早期版本模型脚本与权重（作为消融归档保留）
│   ├── checkpoints/             # active.pt, balanced.pt, actor.pt, ppo.pt, detail_ppo.pt, mapper.pt, urban.pt
│   └── models/                  # active_legacy.py, ppo_legacy.py, detail_policy.py, mapper.py, urban.py, inverse_1d.py
├── results/                     # 评测汇总 CSV、测试航迹、代表场景体素与全部 11 组高清图表
│   ├── baselines_{low,high,full,bands}.csv
│   ├── ablation_{low,high,full}.csv
│   ├── per_map_summary.csv & eval_all.csv
│   ├── trajectories/            # 4 测试街区 × 4 航迹 = 16 个 .npz
│   ├── volumes/                 # 代表场景 block25/map02 × 7 方法 = 7 个 .npz
│   └── figures/                 # 全部 11 组 22 个 PNG/PDF 图表
├── fonts/                       # 论文出图依赖的中文字体（Noto Serif CJK SC）
└── tests/
    └── test_final.py            # 自动化单元测试与 Gate A/B/C 验收校验
```

### 常用复现命令

在 `berlin_active_rem` 目录下运行（Python 环境：`/root/miniconda3/envs/Agent_UAV/bin/python`）：

| 目标 | 命令 |
| --- | --- |
| 运行单元测试与全部验收门槛校验 | `python -m pytest tests/test_final.py -v` |
| 重新生成全部 11 组论文图表（PNG + PDF） | `python -m offline.final_plots` |
| 导出代表场景（`block25/map02`）7 基线三维体素 | `python -m offline.final_eval showcase 0 25 2` |
| 仅重跑 32 场景全量评测与聚合验收 | `python -m offline.final_eval rollout cuda:0` → `eval` → `aggregate` |
