# 独立 PySCF 脚本接口约定

[English version](standalone_api.md)

当目标计算池未注册 `pyscf` 绑定、任务通过直接 `job_start` 提交独立 PySCF Python 脚本时，遵循以下接口与工作流约定。

## 1. 几何优化对象边界与优化后 SCF

`pyscf.geomopt.geometric_solver.kernel(mf, ...)` 返回 `(converged, opt_mol)`，其中 `opt_mol` 是优化后坐标对应的新 `Mole` 对象，原 `mf` 仍绑定在初始几何上。报告最终能量或计算 Hessian 前，应基于 `opt_mol` 重建 SCF 对象并收敛 `mf_opt.kernel()`。

```python
from pyscf.geomopt.geometric_solver import kernel as geometric_kernel

converged, opt_mol = geometric_kernel(mf, maxsteps=150, transition=is_ts)
if not converged:
    raise RuntimeError("geometry optimization did not converge")

mf_opt = build_mf(opt_mol)
energy = mf_opt.kernel()
if not mf_opt.converged:
    raise RuntimeError("SCF at optimized geometry did not converge")
```

## 2. 解析 Hessian 与谐振频率接口

通过收敛后的 SCF 对象调用 `mf_opt.Hessian().kernel()`，得到形状为 `(natm, natm, 3, 3)` 的 Hessian 张量。将其按 `(opt_mol, hess, imaginary_freq=False)` 传入 `pyscf.hessian.thermo.harmonic_analysis`，可直接获得可直接 JSON 序列化的有符号实数波数（虚频为负值）及振动简正模式 `norm_mode`。

```python
from pyscf.hessian import thermo

hess = mf_opt.Hessian().kernel()
freq = thermo.harmonic_analysis(opt_mol, hess, imaginary_freq=False)
wavenumbers = [float(v) for v in freq["freq_wavenumber"]]
```

## 3. 坐标导出与简正模式端点微扰

使用 `opt_mol.atom_coords(unit="Angstrom")` 直接获取埃单位坐标。对鞍点候选做双侧端点弛豫时，沿目标虚频对应的简正模式 `freq["norm_mode"][idx]`（形状 `(natm, 3)`）按有界原子步幅（通常 `0.10–0.20 Å`）做 `+`、`-` 双向位移，再以极小点模式（`transition=False`）分别优化。

## 4. 轻量验证与分阶段落盘

提交高耗时正式作业前，先用最小测试输入（小基组与短步数）端到端验证脚本的完整执行与序列化路径。多阶段脚本在每个阶段完成后即落盘中间几何文件，便于后续频率或端点步骤直接从已收敛结构续算。
