# 专业分析与候选比较

这些接口显式调用，不自动进入标注或日常配方。均读源文件、写新的仓库外目录；`record.json` 的 `candidate` / `hold` 不代表业务采用。记录输入与实现指纹、参数、资源；不安装后端。完整参数示例和真实文件链在 `tests/run_professional_acceptance.py`，合成永久回归在 `tests/test_professional.py`。

## 路网与设施：`network.py`

保真源节点建图、受约束中段接入与需求权重覆盖使用 [路网可达与需求覆盖接口](network-access.md)。以下为兼容保留的旧端点模式，不自动升级成本口径。

```bash
$PY gis-kit/scripts/network.py edges.gpkg --origins origins.gpkg \
  --facilities facilities.gpkg --params network.json --output "$RUN/network"
```

参数为 `edge_id/from/to/direction/speed_kmh` 字段映射、`origin_id/facility_id`、`analysis_crs`、`mode=shortest|fastest`、`snap_m`、`budget`、`turn_restrictions="not_modelled"`、非空 `cost_assumptions`。可选 `facility_sets` 是方案名到设施 ID 数组；存在 `baseline` 时输出新增/失去服务的起点 ID。`max_pairs` 默认 10000。

输入必须是有效二维 LineString 与明确拓扑节点 ID；同节点端点在米制换算后误差不得超过 1e-6m。同坐标不同 ID 不合并，几何交叉不自动连通。方向值 `both/forward/reverse`，最快路径显式正速度 km/h；最短路径成本为米，最快路径为秒。复用 NetworkX 有向多重图与 Dijkstra，平价边稳定选 ID，支持平行边。

点仅吸附最近端点节点（含阈值边界，平局按节点 ID），吸附距离独立记录、未计入行程成本。断网、未吸附、零成本同节点均进入 OD；零长度行程没有线几何。输出 `routes.gpkg`、`service.gpkg` 和 OD/最近设施/覆盖记录。服务区是沿方向的可达路段，不能解释为等时圈面。OSM 高架/桥梁/隧道应依源节点身份保留，不能平面 noding 后冒充原路网。没有转向限制、容量选址最优化或历史交通参数；无路网场景使用下述独立接口。

## 无路网地形成本：`terrain-cost.py`

```bash
$PY gis-kit/scripts/terrain-cost.py dem.tif --friction friction.tif \
  --params walk.json --grass "$EXISTING_GRASS" --output "$RUN/walk"
```

DEM 遵守地形后端的完整、单波段、北向上米制投影格网契约；阻力栅格必须完全同格网，值为非负附加秒/米，**阻力 NoData 明确表示障碍**，DEM 缺值直接拒绝。`start/end:[x,y]` 必须显式位于像元中心，不隐式吸附。另需 `vertical_unit/vertical_datum/source_description`、`walk_coeff:[a,b,c,d]`、负数 `slope_factor`、非负 `friction_lambda/corridor_extra_seconds` 和非空 `cost_assumptions`；可选 `max_pixels` 默认一百万。参数为情景假设，不能由地形推断实测步行速度或安全性。

复用既有 [GRASS r.walk](https://grass.osgeo.org/grass78/manuals/r.walk.html)，八邻域、无骑士步。边成本为 `a*水平距离 + k*有符号高差 + lambda*两端平均阻力*水平距离`；上坡 k=b，中缓下坡 k=c，低于 slope_factor 的陡下坡 k=d。要求 a>0、b/c≥0、d≤0、a+c*slope_factor>0，保证所有坡段有正移动成本。`[.72,6,1.9998,-1.9998]`、断点 -.2125、零阻力下，10m 水平距离上升1m=13.2s、下降1m=5.2002s、下降3m=13.1994s。Horn 坡度图为邻域诊断，寻路使用逐边高差。障碍排除像元节点；对角接触允许，不能解释为具有宽度的连续通行边界。

`from_start` 为起点到各像元成本；`to_end` 在**反号 DEM** 上从终点运行相同算法，得到转置边成本，避免用普通终点出发成本错误代替各像元到终点的成本。`excess_seconds=d(start,v)+d(v,end)-d(start,end)`；走廊为其不超过预声明附加秒数的像元，限定为离散图上允许经过该点的行走路线集合。不可达输出 `reachable=false`、null 成本、空路径 GPKG 和全 NoData 走廊；同起终点为零成本、单像元路径记录、无零长度线。

输出累计成本、回溯方向、超额成本、走廊、坡度/阻力 GeoTIFF、`routes.gpkg` 和记录。路径逐边独立复算，正向总成本与转置场互验；数值容差 1e-7s + 1e-10 相对量级，非业务容差。文件逐值/几何/CRS/单位回读，隔离后端工作目录自动清理。永久手算、Bellman–Ford、障碍/不可达回归见 `test_terrain_cost.py`；真实源 DEM 文件链使用 `run_terrain_cost_acceptance.py`，起终点、坡度阻力和障碍均标为演示假设。

## 密度与空间关联：`spatial-inference.py`

```bash
$PY gis-kit/scripts/spatial-inference.py points.gpkg --params inference.json \
  --backend-python "$EXISTING_PYSAL_PYTHON" \
  --backend-site-packages "$EXISTING_PYSAL_SITE" \
  --backend-proj-data "$EXISTING_PROJ_DATA" --output "$RUN/inference"
```

共用 `id/study/analysis_crs/operation`；输入为有效二维点，稳定 ID 排序后才构建权重。`study` 必须声明研究区与来源选择偏差。

- `operation=infer`：`value/radius_m/permutations/seed`；4—2000 个对象、19—9999 次置换、非负且非常数有限指标、至多 100 万邻接项。距离半径包含边界、不含自身。PySAL 全局和局部 Moran 采用行标准化权重；Gi* 使用二元权重及自身单位权重。全局检验随机标签，局部条件置换；报告 `min(1, 2*p_sim)` 双倍折叠尾概率，分别对局部 Moran 与 Gi* 使用 Benjamini–Yekutieli 多重检验调整。全局包含孤岛但空间滞后为零；局部孤岛及 Gi* 方差未定义值不进入相应推断族。四象限符号自身没有显著性。输出统计 GPKG、权重 IDs/邻居 JSON 和说明。
- `operation=kde`：`bandwidth_m/resolution_m/bounds`，其中 bounds 是分析 CRS 的 `[xmin,ymin,xmax,ymax]`。按格元中心计算二维欧氏高斯核和，单位是记录数/km²。所有输入点须在显式范围内；最多 100 万输出像元。无边界校正、无裁后重新归一化，边界外核尾遗漏，外侧栅格可多出不足一像元。不能解释为人口密度或显著热点；不需要 PySAL 后端。

KDE 在小问题上直接做可分离求和。窄带宽仅计算 9 倍带宽以内的邻域及邻近网格单元，单点被省略贡献最多为峰值的 `exp(-81/2)`。当 `r = resolution_m / bandwidth_m ≤ 1/4`，沿每轴用 16 点中心拉格朗日插值分箱，再做一维高斯卷积。标准高斯的 16 阶导数绝对值不超过 `15!!`（其傅里叶表达式中的标准正态 16 阶绝对矩）；节点乘积上界为 `∏(i+1/2)², i=0…7`。因此每轴归一化插值误差 `ε ≤ 6.075 r^16`，两轴乘积误差最多为 `ε(2+ε)`。每轴拉格朗日权重绝对值和小于 26，因此截断卷积的额外误差至多为 `26² exp(-81/2)`。小于 16 格的轴可直接求值，分析坐标舍入较大则回退到直接求和。

`record.json` 记录算法与绝对近似误差界 `A`（乘以所有记录同处时的密度峰值，并计入分箱坐标精度估计）。当输出值 `D > A`，相对近似误差界为 `A/(D-A)`。这些界描述算法近似，Float64 约简和 FFT 舍入需另外考虑。

推断前提为给定研究区/固定权重下的随机标签或条件置换可交换性；脚本无法从观测值证明此前提。目录筛选、年份不一致、测量机制和邻域选择须写入 study；结果仅为所声明空模型下的探索性统计。已知成对同值/交替结构的 Moran I=+1/-1 另有永久回归，不能据此验证真实目录的代表性。

本机验证了既有 PySAL esda 2.3.1/libpysal 4.5.1/NumPy 1.20.1。单独子进程禁用 JIT，HOME/缓存全部隔离至输出邻接临时目录后清理。适配器仅在进程内将旧 `crand.boolean` 设为 NumPy bool，并为 esda 2.3.1 空邻域置换返回数学上为零的局部空间滞后；不更改任何安装文件或权重。其他对象走原库函数。随机种子只保证已验证版本/执行方式复现，不保证跨架构或 JIT 字节一致。

## 适宜性：`suitability.py`

```bash
$PY gis-kit/scripts/suitability.py objects.gpkg --params scenarios.json --output "$RUN/scores"
```

`id/study/criteria/scenarios` 必填。criteria 为名称到 `{field,low,high,prefer:high|low}` 的映射；采用预声明线性尺度并截断至 0..1。scenarios 为 `{id,weights,threshold}` 数组（1—100 个），每个方案显式给全部指标的有限非负权重，归一化后加权。任一指标缺失即排除，即使该指标权重为零。

可选 `constraints:[{field,min,max}]` 是硬约束；`restriction` 是限制区多边形文件路径，任何相交（含边界接触）剔除整个对象，不自动裁剪。输出每对象—方案分数、指标贡献、排除原因、阈值入选、竞争名次，以及稳定入选/永不入选和名次/分值范围。候选对象几何保留，无隐式连续面插值；只检查所提供情景，稳定不能证明真实适宜。`scenario_comparisons` 以第一个情景为基线，记录归一化权重/阈值变化与分数、名次、新增/失去入选的对象 ID；分数变化阈值 1e-12，名次/入选精确比较。`data_insufficient_ids` 保留缺指标对象；全套分数与几何仍在 scores.gpkg。距离、格网、匹配或配准变化必须先产生相应新输入再重跑，现有报告不声称测试这些未提供的输入变化。

## 水系诊断与非线性研究

`hydro-review.py rivers.gpkg streams.tif --params policy.json --output DIR` 使用冻结 `id/spacing_m/tolerance_m/min_matched_fraction/rationale`，复用沿线采样，计算参考样点至正值候选河网像元中心的距离。范围外计为不匹配并 hold；百分比是等间距采样近似，不能冒充精确长度占比。仅邻近性通过不等于流域/上下游一致。`trace_d8` 按 GRASS 的 D8 方向码追踪，显式记录边界、洼地、缺失与循环；它不重新推导流向。真实 Next_down 方向检查及地图在 `tests/run_hydro_consistency_acceptance.py`，任何端点歧义保留 hold。

```bash
$PY gis-kit/scripts/nonlinear-georef.py source.png gcps.json --params policy.json \
  --backend-gdalwarp "$EXISTING_GDALWARP" --output "$RUN/tps"
```

复用仿射控制点、图框与来源哈希的契约。至少 6 个 fit 点拟合插值 TPS，至少 4 个冻结 check 点独立验收，并保留仿射基准。policy 继续使用 `grid_step_px/max_inverse_error_px/max_roundtrip_px/max_condition/resolution/resampling/rationale`。诊断格网和逆向门槛均以源像素度量，输出分辨率以目标 CRS 单位度量。保留 Rasterio GDAL 原生正向、逆向样条和有限差分的冻结验收。解析诊断另用 GDAL 逆向样条作为初值，以解析 Jacobian 做阻尼 Newton 迭代，并按 GCP ID 或像素坐标记录未收敛的点。报告的 `check`、`diagnostics` 和 `points` 顶层数值来自原生 GDAL，`analytic` 子项给出解析结果。报告逐 GCP 记录两种正向求值的差值，并汇总诊断格网的差值。图框、check 点和双空间残差仍写入记录，任何门槛未通过时不发布 TIFF 或矢量成果。

### 连续域 TPS 证书

`tps-certificate.json` 包含拟合系数、区间证据、图框包围盒和可重放的四叉树叶节点。将源坐标等比缩放为二进制标度，以 `q = ||x - p||²`、`U(q) = q ln(q)` 为基函数。拟合系数的区间由数值解的预条件残差得到。对拟合方程 `Mc = b` 和近似逆矩阵 `R`，若向外舍入后的 `||I - RM||∞ < 1`，则系数误差上界为 `||R(b - Mĉ)||∞ / (1 - ||I - RM||∞)`。中心处的梯度取连续极限零。跨中心的单元使用 `r|1 + ln(r²)|` 的径向极值包住梯度，避开该处 Hessian 的对数奇异性。

每个通过的单元证明沿仿射基准的有向行列式严格为正，且 `||J||²_F / |det J| = κ + 1/κ` 的区间上界满足声明的条件数门槛。由于源像素 y 向下，正常配准的原始行列式可以为负。完全位于图框外或孔洞内的单元使用有理数相交测试排除。证书在样点处证实符号反转时记录反例坐标，也能记录独立的条件数反例。达到细分上限仍有未决单元时保持 hold，包括不能以严格界排除的零行列式。正行列式只证明局部单射。若四叉树覆盖的整个包围盒上，固定预条件后的 Jacobian 对称部分均正定，则沿任意两点的线段积分证明全局单射，证书另外记录这个结论。仓库内的 `_tps.verify_certificate` 可用同一 `affine.json` 中的 fit 像素、`target_world` 与图框重放并验证证书。

实际栅格重采样调用既有 `gdalwarp -tps -et 0` 并关闭外层 0.125px 变换近似。解析证书量化由冻结 fit 点定义的插值函数，GDAL 栅格路径继续使用原生浮点变换和逆向样条。永久回归在非半像元平局位置按独立 GDAL 逆变换核对最近邻源像素，严格零误差。源框和孔洞以 alpha 掩膜，输出格网的表达误差门槛为 1e-9 像元。

### 目标 CRS 矢量弦高公差

可选 `--pixel-vectors sampled.gpkg --pixel-manifest export.json --vector-tolerance-world 0.01` 交接由原标注导出器沿曲线采样的像素候选。单位来自目标 CRS 轴，结果写明最大弦偏差上界。也可同时指定 `--vector-step-px` 限制像素分段长度，或沿用仅指定 `--vector-step-px` 的旧交接。目标 CRS 公差模式在原像素折线每段上递归细分。远离 fit 点时，用局部二阶导上界除以 8 控制线性插值误差；含 fit 点时，改用一阶导数区间宽度除以 4，并计入目标顶点舍入误差。弦高证明覆盖已采样像素折线的 TPS 像，原曲线采样公差另行记录。

交接先检查原图与 GPKG 哈希及 `sampling_tolerance_pixels`，只接收完全位于有效图框内的对象。跨框、穿过孔洞、空或无效的对象列为遗漏。输出保留面孔洞、属性、未解决像素问题和原始文件副本，并回读逐几何、属性及 CRS。程序不会变换贝塞尔控制柄或评估地面与历史真实性。

资源中 SELF RSS 是本进程高水位，CHILDREN 是已结束子进程的最大 RSS；均不声称并发进程树峰值。测试没有相同口径性能改善结论。
