"""Analysis steps: operating profiles, ageing fit, compliance years, strategies, risk, sensitivity and warranty.

Usage:
    from bess_augment import pipeline
    profiles = pipeline.build_profiles(cfg, prices, Path("data"), jobs=8)
    res = pipeline.analyse(cfg, profiles, fit, jobs=8)
"""
from __future__ import annotations

import logging
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from bess_augment import config as C
from bess_augment.aging import AgingModel, Stress, fit_cells, load_cells, profile_stress
from bess_augment.dispatch import ArbitrageParams, ProfileResult, ReserveParams, reserve_profile, run_arbitrage
from bess_augment.economics import Economics, cashflows
from bess_augment.fleet import Case, Event, Plan, simulate
from bess_augment.risk import required_bol, run_adaptive, run_fixed, sample_case, sample_table, summarize
from bess_augment.strategies import best_per_count, bridge_plan, optimise_sizes, search
from bess_augment.warranty import check

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------------------------------------------------
# Operating profiles
# ---------------------------------------------------------------------------------------------------------------------

def _profile_path(data_dir: Path, name: str, d: float) -> Path:
    return data_dir / "profiles" / f"{name}_{d:g}h.npz"


def _save(path: Path, r: ProfileResult) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(path, soc=r.soc.astype(np.float32), dt=r.dt_hours, rev=r.daily["revenue_pln"].to_numpy(),
                        dis=r.daily["discharged_mwh"].to_numpy(), revenue=r.revenue_per_year,
                        discharged=r.discharged_per_year)


def _load(path: Path) -> ProfileResult:
    z = np.load(path)
    daily = pd.DataFrame({"revenue_pln": z["rev"], "discharged_mwh": z["dis"]})
    return ProfileResult(soc=z["soc"].astype(float), dt_hours=float(z["dt"]), daily=daily,
                         revenue_per_year=float(z["revenue"]), discharged_per_year=float(z["discharged"]))


def build_profiles(cfg: dict, prices: pd.DataFrame | None, data_dir: Path, jobs: int = 1,
                   refresh: bool = False) -> dict[tuple[str, float], ProfileResult]:
    """Every operating profile of ``cfg['profiles']`` at each of its durations (cached in data/profiles)."""
    b = cfg["battery"]
    out = {}
    for name, spec in cfg["profiles"].items():
        for d in spec["durations"]:
            path = _profile_path(data_dir, name, d)
            if path.exists() and not refresh:
                out[(name, d)] = _load(path)
                continue
            if spec["kind"] == "arbitrage":
                if prices is None:
                    raise RuntimeError(f"profile {name} {d} h not cached and no prices given")
                lo, hi = spec.get("window", [0.0, 1.0])
                p = ArbitrageParams(power_mw=b["power_mw"], energy_mwh=b["power_mw"] * d, rte=b["rte"], soc_lo=lo,
                                    soc_hi=hi, max_cycles=spec.get("max_cycles", np.inf),
                                    wear_cost=spec.get("wear_cost", 1.0))
                r = run_arbitrage(prices, p, jobs=jobs)
            else:
                r = reserve_profile(b["power_mw"] * d, b["power_mw"], days=365, seed=spec.get("seed", 1),
                                    p=ReserveParams(rte=b["rte"], **spec.get("params", {})))
            _save(path, r)
            log.info("profile %s %g h: %.0f PLN/MW-yr, %.0f MWh discharged/yr", name, d, r.revenue_per_year,
                     r.discharged_per_year)
            out[(name, d)] = r
    return out


def stresses(profiles: dict) -> dict[tuple[str, float], Stress]:
    return {k: profile_stress(r.soc, r.dt_hours) for k, r in profiles.items()}


def profile_summary(cfg: dict, profiles: dict, stress: dict) -> pd.DataFrame:
    rows = []
    for (name, d), r in profiles.items():
        s = stress[(name, d)]
        h = s.depth_hist
        rows.append({"profile": name, "label": cfg["profiles"][name]["label"], "duration_h": d,
                     "revenue_pln_per_mw_year": r.revenue_per_year, "discharged_mwh_per_year": r.discharged_per_year,
                     "cycles_per_day": r.discharged_per_year / 365 / (cfg["battery"]["power_mw"] * d),
                     "rainflow_fec_per_year": s.fec_per_year, "mean_soc": s.mean_soc,
                     "efc_share_depth_below_20pct": float(h["efc"].iloc[:3].sum() / max(h["efc"].sum(), 1e-12)),
                     "efc_share_depth_above_80pct": float(h["efc"].iloc[-1] / max(h["efc"].sum(), 1e-12))})
    return pd.DataFrame(rows)


def revenue_curve(profiles: dict, name: str) -> pd.Series:
    pts = {d: r.revenue_per_year for (n, d), r in profiles.items() if n == name}
    return pd.Series(pts).sort_index()


def curve_for(cfg: dict, profiles: dict, name: str, duration: float) -> tuple[pd.Series | None, float]:
    """Revenue curve of a profile by usable duration, and the scale applied to it (window profiles use the curve of
    their parent profile, scaled by their revenue at the nominal duration)."""
    spec = cfg["profiles"][name]
    if spec["kind"] != "arbitrage":
        return None, 1.0
    own = revenue_curve(profiles, name)
    if "parent" not in spec:
        return own, 1.0
    parent = revenue_curve(profiles, spec["parent"])
    return parent, float(own.loc[duration] / parent.loc[duration])


# ---------------------------------------------------------------------------------------------------------------------
# One battery, profile and temperature: compliance years and strategies
# ---------------------------------------------------------------------------------------------------------------------

@dataclass
class Task:
    duration: float
    profile: str
    temp_c: float
    model: AgingModel
    stress: Stress
    curve: pd.Series | None
    revenue_scale: float
    discharged_per_year: float
    cfg: dict
    scenarios: dict                 # label -> Economics (first = base)
    full: bool = True               # search the schedules (False: compliance years only)
    dispatch: str = "nominal"       # "nominal" (fixed product) or "available" (all available energy dispatched)
    stress_grid: tuple = ()         # ((duration_h, Stress), ...) for dispatch = "available"
    capture_rates: tuple = ()       # re-optimise the free-size plans at these capture rates


def make_case(cfg: dict, model: AgingModel, stress: Stress, duration: float, temp_c: float,
              dispatch: str = "nominal", stress_grid: tuple = ()) -> Case:
    p = cfg["battery"]["power_mw"]
    return Case(model, stress, temp_c, e_op=p * duration, e_req=C.requirement_mwh(cfg, p, duration),
                years=cfg["capacity_market"]["contract_years"], steps_per_year=cfg["analysis"]["steps_per_year"],
                dispatch=dispatch, power_mw=p, stress_grid=stress_grid)


def stress_grid(stress: dict, profile: str) -> tuple:
    """((duration_h, Stress), ...) of every duration a profile was solved for, sorted."""
    return tuple(sorted(((d, s) for (n, d), s in stress.items() if n == profile), key=lambda t: t[0]))


def compliance_years(case: Case, margins: list[float]) -> list[dict]:
    rows = []
    for m in margins:
        t = simulate(Plan("none", case.e_op * (1 + m)), case)
        short = t.loc[t["shortfall_frac"] > 1e-9, "year"]
        rows.append({"bol_margin": m, "first_short_year": int(short.iloc[0]) if len(short) else 0,
                     "energy_end_mwh": float(t["avail_end_mwh"].iloc[-1]),
                     "soh_end": float(t["soh_initial_modules"].iloc[-1])})
    return rows


def run_task(task: Task) -> dict:
    cfg, a = task.cfg, task.cfg["analysis"]
    case = make_case(cfg, task.model, task.stress, task.duration, task.temp_c, task.dispatch, task.stress_grid)
    key = {"duration_h": task.duration, "profile": task.profile, "temp_c": task.temp_c, "dispatch": task.dispatch}
    base = Plan("none", case.e_op)
    out = {}
    if task.dispatch == "nominal":
        key0 = {k: v for k, v in key.items() if k != "dispatch"}
        out["soh_path"] = simulate(base, case).assign(**key0)
        out["compliance"] = pd.DataFrame([dict(key0, **r) for r in compliance_years(case, a["bol_margins"])])
    if not task.full:
        return out

    tables: dict[Plan, pd.DataFrame] = {}

    def table(plan: Plan) -> pd.DataFrame:
        if plan not in tables:
            tables[plan] = simulate(plan, case)
        return tables[plan]

    base_econ = next(iter(task.scenarios.values()))

    def npv(plan: Plan, econ: Economics = base_econ) -> float:
        return cashflows(plan, table(plan), econ, task.curve, task.revenue_scale)[1]["npv"]

    aug_ranked = search(case, npv, "augment", a["max_events"], min_bol=case.e_op)
    aug = [p for _, p in aug_ranked]
    rep = [p for _, p in search(case, npv, "replace", a["max_replacements"], min_bol=case.e_op)]
    fixed = bridge_plan(case, a["fixed_augment_years"], "augment")
    candidates = {"none": [base], "overbuild": [p for p in aug if not p.events][:1],
                  "augment_fix": [fixed] if fixed else [], "augment_opt": [p for p in aug if p.events],
                  "replace_opt": [p for p in rep if p.events]}

    # sizes up to 3 x the requirement; when all energy is dispatched, up to the longest duration with a profile
    hi_factor = task.stress_grid[-1][0] * case.power_mw / case.e_req if task.dispatch == "available" else 3.0

    def free_plans(econ: Economics) -> dict:
        """NPV-optimal sizes with shortfall allowed (see :func:`bess_augment.strategies.optimise_sizes`)."""
        def value(plan: Plan) -> float:
            return cashflows(plan, simulate(plan, case), econ, task.curve, task.revenue_scale)[1]["npv"]
        starts = best_per_count(aug_ranked, a["max_events"])
        groups = {"overbuild_npv": [p for p in starts if not p.events], "augment_npv": [p for p in starts if p.events]}
        return {k: optimise_sizes(case, value, s, hi_factor=hi_factor)[1] for k, s in groups.items() if s}

    free = free_plans(base_econ)
    w = C.warranty_from(cfg)
    rows, paths, best_plans = [], [], {}
    for label, econ in task.scenarios.items():
        cands = dict(candidates, **{k: [p] for k, p in free.items()}) if label == "base" else candidates
        for strat, plans in cands.items():
            if not plans:
                continue
            vals = [cashflows(p, table(p), econ, task.curve, task.revenue_scale) for p in plans]
            i = int(np.argmax([v[1]["npv"] for v in vals]))
            plan, (cf, pv) = plans[i], vals[i]
            wc = check(w, task.discharged_per_year, plan.bol_mwh, cfg["battery"]["power_mw"], task.temp_c,
                       table(plan)["soh_initial_modules"], task.stress.mean_soc)
            rows.append(dict(key, scenario=label, strategy=strat, plan=plan.label(), bol_mwh=plan.bol_mwh,
                             n_events=len(plan.events),
                             added_mwh=sum(e.size for e in plan.events if e.kind == "augment"),
                             warranty_break_year=wc["break_year"] if task.dispatch == "nominal" else np.nan,
                             **pv))
            if label == "base":
                best_plans[strat] = plan
                paths.append(table(plan).assign(strategy=strat, **key).merge(cf, on="year"))
    out["strategies"] = pd.DataFrame(rows)
    out["paths"] = pd.concat(paths, ignore_index=True)
    if task.dispatch == "nominal":
        out["plans"] = {(task.duration, task.profile, task.temp_c): best_plans}
        grid = [(p.events[0].year, p.events[1].year, npv(p)) for p in aug if len(p.events) == 2]
        out["schedule_grid"] = pd.DataFrame(grid, columns=["year_1", "year_2", "npv"]).groupby(
            ["year_1", "year_2"], as_index=False)["npv"].max().assign(**key0)
    capture = []
    for c in task.capture_rates:
        econ_c = replace(base_econ, arbitrage_capture=c)
        for strat, plan in free_plans(econ_c).items():
            cf, pv = cashflows(plan, table(plan), econ_c, task.curve, task.revenue_scale)
            capture.append(dict(key, capture_rate=c, strategy=strat, plan=plan.label(), **pv))
    if capture:
        out["capture_free"] = pd.DataFrame(capture)
    return out


def _scenarios(cfg: dict, duration: float, sensitivity: bool, dispatch_all: bool = False) -> dict:
    p, L = cfg["battery"]["power_mw"], cfg["capacity_market"]["contract_years"]
    out = {"base": C.economics_for(cfg, p, duration, L, dispatch_all=dispatch_all)}
    if sensitivity:
        c = cfg["costs"]
        for x in c["augment_premiums"]:
            if x != c["augment_premium"]:
                out[f"premium_{x:.0%}"] = C.economics_for(cfg, p, duration, L, augment_premium=x)
        for x in c["augment_fixed_values"]:
            if x != c["augment_fixed_pln_per_mw"]:
                out[f"eventcost_{x / 1000:.0f}k"] = C.economics_for(cfg, p, duration, L, augment_fixed=x)
        for d in cfg["costs"]["decline"]:
            if d != cfg["costs"]["decline_base"]:
                out[f"decline_{d}"] = C.economics_for(cfg, p, duration, L, decline=d)
        for r in cfg["economics"]["discount_rates"]:
            if r != cfg["economics"]["discount_rate"]:
                out[f"discount_{r:.0%}"] = C.economics_for(cfg, p, duration, L, discount_rate=r)
        for v in cfg["capacity_market"]["vintages"]:
            if v != cfg["capacity_market"]["base_vintage"]:
                out[f"vintage_{v}"] = C.economics_for(cfg, p, duration, L, vintage_name=v)
    return out


def analyse(cfg: dict, profiles: dict, model: AgingModel, jobs: int = 1) -> dict:
    """Compliance years for every profile, duration and temperature; strategies where configured."""
    st = stresses(profiles)
    a = cfg["analysis"]
    tasks = []
    for (name, d), s in st.items():
        if d not in cfg["battery"]["durations_h"]:
            continue                                     # other durations only give the revenue curves
        curve, scale = curve_for(cfg, profiles, name, d)
        for t in a["temperatures_c"]:
            full = name in a["strategy_profiles"] and (t == a["temp_c"] or name == a["base_profile"])
            sens = name == a["base_profile"] and t == a["temp_c"]
            tasks.append(Task(d, name, t, model, s, curve, scale, profiles[(name, d)].discharged_per_year, cfg,
                              _scenarios(cfg, d, sens), full,
                              capture_rates=tuple(cfg["economics"]["capture_rates"]) if sens else ()))
            if name in a["dispatch_all_profiles"] and t == a["temp_c"]:
                tasks.append(Task(d, name, t, model, s, revenue_curve(profiles, name), 1.0,
                                  profiles[(name, d)].discharged_per_year, cfg,
                                  _scenarios(cfg, d, False, dispatch_all=True), True, "available",
                                  stress_grid(st, name)))
    tasks.sort(key=lambda t: not t.full)                 # long tasks first
    log.info("%d tasks (%d with strategy search)", len(tasks), sum(t.full for t in tasks))
    if jobs > 1:
        with ProcessPoolExecutor(jobs) as ex:
            results = list(ex.map(run_task, tasks))
    else:
        results = [run_task(t) for t in tasks]
    out = {}
    for k in ("soh_path", "compliance", "strategies", "paths", "schedule_grid", "capture_free"):
        parts = [r[k] for r in results if k in r]
        out[k] = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    out["plans"] = {}
    for r in results:
        out["plans"].update(r.get("plans", {}))
    out["stress"] = st
    out["strategies"] = add_restrict(cfg, out["strategies"])
    return out


def add_restrict(cfg: dict, strat: pd.DataFrame) -> pd.DataFrame:
    """Strategy (c): the best plan of each restricted profile, compared with the base profile's strategies."""
    a = cfg["analysis"]
    extra = []
    for name in a["restricted_profiles"]:
        r = strat[(strat["profile"] == name) & (strat["dispatch"] == "nominal")
                  & (strat["strategy"].isin(["overbuild", "augment_opt", "replace_opt"]))]
        if r.empty:
            continue
        best = r.loc[r.groupby(["duration_h", "temp_c", "scenario"])["npv"].idxmax()].copy()
        best["restricted_profile"] = name
        best["plan"] = best["strategy"] + " under " + name + ": " + best["plan"]
        best["strategy"] = "restrict_" + name
        best["profile"] = a["base_profile"]
        extra.append(best)
    out = pd.concat([strat] + extra, ignore_index=True)
    keys = ["duration_h", "profile", "temp_c", "scenario", "dispatch"]
    out["npv_vs_best"] = out["npv"] - out.groupby(keys)["npv"].transform("max")
    return out


def capture_sensitivity(cfg: dict, strat: pd.DataFrame, free: pd.DataFrame | None = None) -> pd.DataFrame:
    """Every strategy of the base profile (base case and temperature, fixed product) at the capture rates of
    ``cfg['economics']['capture_rates']``. Arbitrage revenue is the only cash flow proportional to the capture rate,
    so NPV(c) = NPV(c0) + (c / c0 - 1) PV_arbitrage(c0) for a plan that is kept. The compliant strategies keep the plan
    chosen at the base rate c0: a compliant plan of a battery of up to 4 h always has its operating energy available
    (the requirement), so all compliant plans of a profile earn the same revenue and their ranking does not depend on
    the rate. The free-size plans (``free``, from :func:`run_task`) are re-optimised at every rate."""
    a, e = cfg["analysis"], cfg["economics"]
    s = strat[(strat["profile"] == a["base_profile"]) & (strat["temp_c"] == a["temp_c"])
              & (strat["scenario"] == "base") & (strat["dispatch"] == "nominal")
              & ~strat["strategy"].isin(["overbuild_npv", "augment_npv"])]
    parts = []
    for c in e["capture_rates"]:
        f = c / e["arbitrage_capture"]
        parts.append(pd.DataFrame({"capture_rate": c, "duration_h": s["duration_h"], "strategy": s["strategy"],
                                   "plan": s["plan"], "pv_arbitrage": s["pv_arbitrage"] * f,
                                   "npv": s["npv"] + (f - 1) * s["pv_arbitrage"],
                                   "shortfall_mw_years": s["shortfall_mw_years"]}))
    if free is not None and not free.empty:
        f = free[free["dispatch"] == "nominal"]
        parts.append(f[["capture_rate", "duration_h", "strategy", "plan", "pv_arbitrage", "npv",
                        "shortfall_mw_years"]])
    out = pd.concat(parts, ignore_index=True)
    keys = [out["capture_rate"], out["duration_h"]]
    aug = out["npv"].where(out["strategy"] == "augment_opt")
    out["npv_vs_augment_opt"] = out["npv"] - aug.groupby(keys).transform("max")
    out["npv_vs_best"] = out["npv"] - out["npv"].groupby(keys).transform("max")
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Ageing-model exponents
# ---------------------------------------------------------------------------------------------------------------------

@lru_cache(maxsize=None)
def fit_for(z_cal: float | None, z_cyc: float | None) -> dict:
    """Cell fit with the given exponents (None: fitted), cached."""
    return fit_cells(z_cal=z_cal, z_cyc=z_cyc)


def _soh_path(case: Case, **key) -> pd.DataFrame:
    """State of health of a battery built to its nominal energy, by contract year."""
    t = simulate(Plan("x", case.e_op), case)
    return pd.DataFrame(dict(key, year=np.r_[0, t["year"]], soh=np.r_[1.0, t["soh_initial_modules"]]))


def _exponent_task(args) -> tuple[list[dict], list[pd.DataFrame]]:
    cfg, name, z, stress, curves = args
    a = cfg["analysis"]
    fit = fit_for(*z)
    m = fit["model"]
    rows, paths = [], []
    for (d, s), (curve, scale) in zip(stress, curves):
        case = make_case(cfg, m, s, d, a["temp_c"])
        econ = C.economics_for(cfg, cfg["battery"]["power_mw"], d, case.years)

        def npv(plan: Plan, case=case, econ=econ, curve=curve, scale=scale) -> float:
            return cashflows(plan, simulate(plan, case), econ, curve, scale)[1]["npv"]

        ranked = search(case, npv, "augment", a["max_events"], min_bol=case.e_op)
        ob = next((v, p) for v, p in ranked if not p.events)
        aug = next((v, p) for v, p in ranked if p.events)
        comp = {f"first_short_year_{mm:.0%}": r["first_short_year"]
                for mm, r in zip(a["bol_margins"], compliance_years(case, a["bol_margins"]))}
        path = _soh_path(case, variant=name, duration_h=d)
        rows.append(dict(variant=name, z_cal=m.z_cal, z_cyc=m.z_cyc, duration_h=d,
                         rmse_calendar_pct=fit["calendar"].rmse_pct, rmse_cycle_pct=fit["cycle"].rmse_pct,
                         soh_17=float(path["soh"].iloc[-1]), **comp, overbuild_mwh=ob[1].bol_mwh,
                         augment_plan=aug[1].label(), augment_added_mwh=sum(e.size for e in aug[1].events),
                         npv_augment=aug[0], npv_overbuild_vs_augment=ob[0] - aug[0],
                         best_compliant=ranked[0][1].label()))
        paths.append(path)
    return rows, paths


def exponent_sensitivity(cfg: dict, stress: dict, curves: dict, jobs: int = 1) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Headline numbers of the base profile and temperature (fixed product) for every exponent variant of the
    config, and the state of health when each of the twelve cells is left out of the fit (central exponents).
    Returns the table and the state of health by contract year of every variant and left-out cell."""
    a = cfg["analysis"]
    durs = cfg["battery"]["durations_h"]
    st = [(d, stress[(a["base_profile"], d)]) for d in durs]
    cv = [curves[(a["base_profile"], d)] for d in durs]
    args = [(cfg, name, z, st, cv) for name, z in C.exponent_variants(cfg).items()]
    if jobs > 1:
        with ProcessPoolExecutor(min(jobs, len(args))) as ex:
            parts = list(ex.map(_exponent_task, args))
    else:
        parts = [_exponent_task(x) for x in args]
    rows = [r for p in parts for r in p[0]]
    paths = [q for p in parts for q in p[1]]
    cells = load_cells()
    zc, zy = C.exponent_variants(cfg)["central"]
    for cell in cells["cell"].unique():
        m = fit_cells(cells[cells["cell"] != cell], z_cal=zc, z_cyc=zy)["model"]
        for d, s in st:
            path = _soh_path(make_case(cfg, m, s, d, a["temp_c"]), variant=f"without {cell}", duration_h=d)
            rows.append(dict(variant=f"without {cell}", z_cal=zc, z_cyc=zy, duration_h=d,
                             left_out_mode=cells.loc[cells["cell"] == cell, "mode"].iloc[0],
                             soh_17=float(path["soh"].iloc[-1])))
            paths.append(path)
    return pd.DataFrame(rows), pd.concat(paths, ignore_index=True)


# ---------------------------------------------------------------------------------------------------------------------
# Risk, warranty
# ---------------------------------------------------------------------------------------------------------------------

def _mc_values(plan: Plan, sizes: np.ndarray, bol, res: dict, econ: Economics, curve, scale) -> np.ndarray:
    """NPV and PV of battery capex (initial build + actions) of every Monte Carlo sample, shape (B, 2)."""
    n = res["avail_end"].shape[1]
    bol = np.broadcast_to(np.asarray(bol, float), (n,))
    out = np.empty((n, 2))
    for j in range(n):
        ev = tuple(Event(e.year, e.kind, float(sizes[k, j])) for k, e in enumerate(plan.events))
        pv = cashflows(Plan("mc", float(bol[j]), ev), sample_table(res, j), econ, curve, scale)[1]
        out[j] = pv["npv"], pv["capex0"] + pv["pv_augment"] + pv["pv_replace"]
    return out


def _band(res: dict, **key) -> pd.DataFrame:
    e = res["avail_end"]
    return pd.DataFrame(dict(key, year=np.arange(1, e.shape[0] + 1), p05=np.quantile(e, 0.05, 1),
                             p50=np.quantile(e, 0.5, 1), p95=np.quantile(e, 0.95, 1)))


def risk(cfg: dict, fit: dict, stress: dict, plans: dict, curves: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Monte Carlo of the ageing model at the base temperature, once with the exponents of the central model and once
    with sampled exponents: risk of the central designs (fixed sizes), and designs for a given probability of
    compliance (overbuild sized at a quantile of the required energy; for augmentation the first segment at that
    quantile and later actions sized adaptively)."""
    r, a = cfg["risk"], cfg["analysis"]
    rows, bands = [], []
    for name in r["profiles"]:
        for d in cfg["profiles"][name]["durations"]:
            key = (d, name, a["temp_c"])
            if key not in plans:
                continue
            case = make_case(cfg, fit["model"], stress[(name, d)], d, a["temp_c"])
            econ = C.economics_for(cfg, cfg["battery"]["power_mw"], d, case.years)
            curve, scale = curves[(name, d)]
            for exps in ("fixed", "sampled"):
                z_grid = (r["z_cal_grid"], r["z_cyc_grid"]) if exps == "sampled" else None
                mc = sample_case(case, fit, r["samples"], r["temp_sd_c"], r["seed"], fit_for=fit_for, z_grid=z_grid)
                for strat in r["strategies"]:
                    plan = plans[key].get(strat)
                    if plan is not None:
                        tag = dict(duration_h=d, profile=name, strategy=strat, exponents=exps)
                        _risk_plan(r, plan, case, mc, econ, curve, scale, tag, rows, bands)
            log.info("risk %s %g h done", name, d)
    return pd.DataFrame(rows), pd.concat(bands, ignore_index=True)


def _risk_plan(r: dict, plan: Plan, case: Case, mc: Case, econ: Economics, curve, scale, tag: dict, rows: list,
               bands: list) -> None:
    res = run_fixed(plan, mc)
    sizes = np.array([[e.size] * r["samples"] for e in plan.events], float).reshape(len(plan.events), r["samples"])
    v = _mc_values(plan, sizes, plan.bol_mwh, res, econ, curve, scale)
    rows.append(dict(tag, design="central (P50), fixed sizes", bol_mwh=plan.bol_mwh, **summarize(res),
                     mean_npv=float(v[:, 0].mean()), mean_pv_battery_capex=float(v[:, 1].mean())))
    bands.append(_band(res, design="central", **tag))
    first = plan.events[0].year if plan.events else case.years + 1
    need = required_bol(mc, first, case.e_op, 4 * case.e_req)
    for q in r["quantiles"]:
        bol_q = float(np.quantile(need, q))
        if plan.events:
            res_q, sizes_q = run_adaptive(plan, mc, bol=bol_q)
            design = f"P{q * 100:.0f} first segment, adaptive sizes"
        else:
            res_q, sizes_q = run_fixed(Plan(plan.name, bol_q), mc), np.empty((0, r["samples"]))
            design = f"P{q * 100:.0f} overbuild"
        v = _mc_values(plan, sizes_q, bol_q, res_q, econ, curve, scale)
        rows.append(dict(tag, design=design, bol_mwh=bol_q, **summarize(res_q),
                         mean_npv=float(v[:, 0].mean()), mean_pv_battery_capex=float(v[:, 1].mean())))
        bands.append(_band(res_q, design=f"P{q * 100:.0f}", **tag))


def warranty_table(cfg: dict, profiles: dict, stress: dict, paths: pd.DataFrame) -> pd.DataFrame:
    w = C.warranty_from(cfg)
    a = cfg["analysis"]
    rows = []
    for (name, d), r in profiles.items():
        p = paths[(paths["profile"] == name) & (paths["duration_h"] == d) & (paths["temp_c"] == a["temp_c"])]
        if p.empty:
            continue
        c = check(w, r.discharged_per_year, cfg["battery"]["power_mw"] * d, cfg["battery"]["power_mw"], a["temp_c"],
                  p["soh_initial_modules"].to_numpy(), stress[(name, d)].mean_soc)
        rows.append(dict(profile=name, duration_h=d, **c))
    return pd.DataFrame(rows)


def call_exposure(cfg: dict, soh_path: pd.DataFrame) -> pd.DataFrame:
    """For every auction vintage: the year the battery without headroom can no longer deliver its obligation
    through the design call, and the penalty it would pay in a year with the configured calls."""
    cm = cfg["capacity_market"]
    pw = cfg["battery"]["power_mw"]
    rows = []
    for (name, d, t), p in soh_path.groupby(["profile", "duration_h", "temp_c"]):
        e = p["avail_end_mwh"].to_numpy()
        for v, spec in cm["vintages"].items():
            obl = C.obligation_mw(cfg, pw, d, v)
            need = C.requirement_mwh(cfg, pw, d, v, mode="call")
            short = np.flatnonzero(e < need - 1e-9)
            pen = C.call_penalty(cfg, e, obl, v)
            revenue = obl * spec["price_pln_per_kw_year"] * 1000
            rows.append({"profile": name, "duration_h": d, "temp_c": t, "vintage": v, "kwd": spec["kwd"],
                         "obligation_mw": obl, "call_requirement_mwh": need,
                         "call_requirement_share": need / (pw * d),
                         "first_call_short_year": int(short[0] + 1) if len(short) else 0,
                         "four_hour_requirement_mwh": C.requirement_mwh(cfg, pw, d, v, mode="four_hour_rule"),
                         "capacity_revenue_pln": revenue, "penalty_last_year_pln": float(pen[-1]),
                         "penalty_share_of_revenue_last_year": float(pen[-1] / revenue) if revenue else np.nan})
    return pd.DataFrame(rows)
