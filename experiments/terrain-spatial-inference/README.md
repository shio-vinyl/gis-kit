# Terrain cost and spatial inference experiments

The experiments use synthetic fixtures and run separately from the production commands. [Issue #81](https://github.com/shio-vinyl/gis-kit/issues/81)

## Reproduce the checks

Run from the repository root with Python 3.10 or later, NumPy and SciPy on Linux or macOS. The optional GRASS comparison also uses the normal GIS Kit dependencies.

```sh
OPENBLAS_NUM_THREADS=1 python experiments/terrain-spatial-inference/verify.py

OPENBLAS_NUM_THREADS=1 python experiments/terrain-spatial-inference/verify.py \
  --grass /path/to/grass \
  --pysal-python /path/to/pysal/python
```

The verifier generates its fixtures, checks numerical thresholds and prints a JSON report. The backend run calls the existing `terrain-cost.py` command and the existing `_pysal_worker.py` adapter in temporary directories. The PySAL invocation uses the adapter's no-JIT mode. Backend results below use GRASS GIS 8.4.1 and PySAL esda 2.3.1, libpysal 4.5.1 and NumPy 1.26.4. The experiment itself was run with Python 3.12, NumPy 2.2.6 and SciPy 1.13.1.

## Continuous terrain travel

`terrain.py` approximates the travel time for a spatially sampled directed metric
`F(v) = max_j {s_j sqrt(vᵀ M v) + b_j·v}`. A single branch gives a Randers metric. To update a cell, the fast sweeps minimize over the continuous edge between each consecutive pair of stencil neighbors. The local cost combines interpolated arrival times at the two neighbors with the cost of traveling from the edge to the cell. Each candidate is an endpoint, a stationary point of a smooth branch or an intersection between branches. Four sweep directions propagate improvements until convergence.

The walking experiment samples the DEM gradient and friction at each cell. Given grade `g`, base walking cost `a`, and declared `r.walk` coefficients `b,c,d`, cost per horizontal metre is

```text
a + lambda * friction + max(b*g, c*g, d*g + (c-d)*break_grade)
break_grade = max(slope_factor, -0.95*a/(c-d))
```

The offset makes the change to the steep-downhill branch continuous. If the declared slope break would leave its norm coefficient below 5% of the base walking cost, the formula moves the break toward zero. With the published default coefficients this moves the break from −0.2125 to about −0.1710. The fitted downhill costs are a modelling choice that needs calibration. Barriers block diagonal contact through excluded cells. The transpose uses `F(-v)` from the destination, and the output retains raw signed corridor excess so that discretization error stays visible.

| Maximum sampled relative error | Grid 41² | Grid 81² | Grid 161² |
| --- | ---: | ---: | ---: |
| Flat circle, fast sweeping | 1.47% | 0.94% | 0.56% |
| Flat circle, eight-neighbor graph | 8.23% | 8.24% | 8.24% |
| Rotated ellipse after subtracting the analytic drift | 3.79% | 2.40% | 1.47% |
| Directed Randers travel time | 5.52% | 3.49% | 2.15% |
| Piecewise walk time on a tilted plane | 13.73% | 9.19% | 6.23% |

The analytic travel time for a constant metric is `F(destination − source)`. The circle, ellipse and tilted plane use fixed-radius samples while cell spacing shrinks. On the off-axis flat route, GRASS and the independent eight-neighbor graph agreed cell for cell. At the target the analytic cost was 10.990 s, fast sweeping gave 11.116 s and GRASS gave 11.746 s.

On a smooth asymmetric DEM and friction field, refinement from 31² through 61² to 121² reduced the absolute forward/transpose endpoint discrepancy from 0.0697 s to 0.0337 s to 0.0165 s. Minimum raw excess on the finest grid was −0.0081 s. This verifies refinement behaviour on a synthetic fixture. A production corridor needs a physical error budget for discretization and a calibrated cost model. High anisotropy, sharp DEM changes and near-barrier accuracy need more evidence.

## Global and local spatial inference

`moran.py` uses CSR row-standardized Moran weights and binary Gi* weights with self included. Global Moran draws shuffle labels. Local draws sample the focal row's remaining labels without replacement and keep the focal value fixed. The implementation groups rows by degree, reuses rank samples across rows and batches the sparse products and gathers. It accumulates upper-tail counts for each statistic and row. It masks island p-values for both local statistics and masks Gi* where its variance is zero.

The Monte Carlo statistic uses `min(1, 2*(min(upper, permutations-upper)+1)/(permutations+1))`. The upper tail includes ties, with a numerical tolerance at the scale of summation roundoff. Exhaustive fixed-label enumeration uses the same folded tail without the Monte Carlo correction. This legacy tail convention can produce an exact folded value of zero on a discrete null with ties. The enumerator is limited to nine observations and checked against an independent integer oracle.

The separate Gaussian null projects the symmetric Moran quadratic form onto the centered subspace. Imhof inversion gives the CDF of the ratio through the quadratic form with coefficients `eigenvalue - observed_I`. For local Moran, the Gaussian calculation conditions on the observed focal centered value and total centered variation. The remaining centered direction is uniform on a sphere, giving a beta CDF for the squared projection onto the centered neighborhood indicator. This analytic mode assumes Gaussian exchangeability. The dense global eigenspectrum experiment is limited to 512 observations.

| Eight-point fixed-label comparison | Value |
| --- | ---: |
| Exact global Moran folded p | 0.600893 |
| Global Moran p, 999 draws | 0.578000 |
| Global Moran p, 99,999 draws | 0.603940 |
| Maximum absolute local Moran p error at 99,999 draws | 0.003517 |
| Maximum absolute Gi* p error at 99,999 draws | 0.006343 |

For the Gaussian null, the global analytic p was 0.622165. An independent 200,000-draw Gaussian simulation differed by 0.001525 for global Moran and at most 0.003770 for local Moran. On Linux the sparse no-JIT run completed 999 permutations on 22,500 observations with 89,400 directed neighbor entries in 2.18 s. At 1,936 observations and 999 permutations, the sparse in-process calculation took 0.226 s and the PySAL worker took 2.89 s including process startup and JSON I/O. This was a 12.8× wall-time ratio for those invocation paths.

The PySAL adapter matched the observed Moran and Gi* statistics to the verifier's numerical tolerance. At 9,999 draws the largest local Moran p difference was 0.1903, with exact inclusive ties giving 0.190476 and PySAL giving 0.0002. Enumerating the possible tie allocations puts those results within the same folded-tail range up to Monte Carlo error. The comparison shows why downstream users need a declared floating-point tie policy and a fresh validation before changing backends.

## CLI decision

Keep both methods here for research use. Terrain needs calibration and usable corridor error bounds. Sparse inference needs an explicit tie policy and full workflow checks, including multiple testing outputs. The Gaussian model also requires authors to choose and document its null hypothesis.
