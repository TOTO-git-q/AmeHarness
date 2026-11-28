"""Subgroup Cox models for the SGLT2i-HF interim analysis.

v2: stratify by centre, add the NT-proBNP subgroup and an interaction test per subgroup.
"""
import numpy as np
import pandas as pd
from lifelines import CoxPHFitter
from lifelines.statistics import proportional_hazard_test

SUBGROUPS = {
    "age": lambda d: d["年龄"] >= 65,
    "sex": lambda d: d["性别"] == "女",
    "diabetes": lambda d: d["糖尿病"] == "是",
    "egfr": lambda d: d["eGFR"] < 60,
    "ntprobnp": lambda d: d["NT-proBNP"] >= 1000,
}


def load(path="原始数据.xlsx"):
    df = pd.read_excel(path, sheet_name="原始数据")
    df = df.dropna(subset=["NT-proBNP"])
    df["treat"] = (df["组别"] == "SGLT2i").astype(int)
    return df


def fit_hr(df, strata=("中心",)):
    cph = CoxPHFitter()
    cols = ["随访天数", "事件", "treat", *strata]
    cph.fit(df[cols], duration_col="随访天数", event_col="事件", strata=list(strata))
    s = cph.summary.loc["treat"]
    return s["exp(coef)"], s["exp(coef) lower 95%"], s["exp(coef) upper 95%"]


def interaction_p(df, rule):
    d = df.assign(sub=rule(df).astype(int))
    d["treat_x_sub"] = d["treat"] * d["sub"]
    cph = CoxPHFitter()
    cph.fit(d[["随访天数", "事件", "treat", "sub", "treat_x_sub", "中心"]],
            duration_col="随访天数", event_col="事件", strata=["中心"])
    return cph.summary.loc["treat_x_sub", "p"]


def main():
    df = load()
    rows = [("Overall", *fit_hr(df), len(df), np.nan)]
    for name, rule in SUBGROUPS.items():
        p_int = interaction_p(df, rule)
        for flag in (True, False):
            sub = df[rule(df) == flag]
            rows.append((f"{name}={flag}", *fit_hr(sub), len(sub), p_int))
    out = pd.DataFrame(rows, columns=["subgroup", "hr", "lo", "hi", "n", "p_interaction"])
    out.to_csv("subgroup_hr.csv", index=False)
    print(out.round(3).to_string(index=False))
    ph = proportional_hazard_test(CoxPHFitter().fit(df[["随访天数", "事件", "treat"]], "随访天数", "事件"), df)
    print("Schoenfeld p =", round(float(ph.p_value[0]), 3))


if __name__ == "__main__":
    main()
