"""Subgroup Cox models for the SGLT2i-HF interim analysis."""
import pandas as pd
from lifelines import CoxPHFitter

SUBGROUPS = {
    "age": lambda d: d["年龄"] >= 65,
    "sex": lambda d: d["性别"] == "女",
    "diabetes": lambda d: d["糖尿病"] == "是",
    "egfr": lambda d: d["eGFR"] < 60,
}


def load(path="原始数据.xlsx"):
    df = pd.read_excel(path, sheet_name="原始数据")
    df["treat"] = (df["组别"] == "SGLT2i").astype(int)
    return df


def fit_hr(df):
    cph = CoxPHFitter()
    cph.fit(df[["随访天数", "事件", "treat"]], duration_col="随访天数", event_col="事件")
    s = cph.summary.loc["treat"]
    return s["exp(coef)"], s["exp(coef) lower 95%"], s["exp(coef) upper 95%"]


def main():
    df = load()
    rows = [("Overall", *fit_hr(df), len(df))]
    for name, rule in SUBGROUPS.items():
        for flag in (True, False):
            sub = df[rule(df) == flag]
            rows.append((f"{name}={flag}", *fit_hr(sub), len(sub)))
    out = pd.DataFrame(rows, columns=["subgroup", "hr", "lo", "hi", "n"])
    out.to_csv("subgroup_hr.csv", index=False)
    print(out.round(3).to_string(index=False))


if __name__ == "__main__":
    main()
