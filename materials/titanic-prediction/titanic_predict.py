# Titanic: prediction and Kaggle submission files
# Run from the titanic70 folder: uv run python titanic_predict.py

from pathlib import Path
import numpy as np
import pandas as pd
import statsmodels.api as sm
from sklearn.tree import DecisionTreeClassifier
from sklearn.metrics import accuracy_score
from IPython.display import display

DATA_DIR = Path("data")
OUT_DIR = Path("outputs")
OUT_DIR.mkdir(exist_ok=True)
train = pd.read_csv(DATA_DIR / "train.csv")
test = pd.read_csv(DATA_DIR / "test.csv")
assert len(train) == 891 and len(test) == 418, "Kaggle Titanicの元データを確認してください"
assert "Survived" not in test.columns
assert train["Survived"].isin([0, 1]).all()
assert set(train["Survived"]) == {0, 1}
assert test["PassengerId"].notna().all() and test["PassengerId"].is_unique
print("train:", train.shape, "test:", test.shape)


# "family": 単独乗船者中央値＋家族候補を使った年齢補完
# "median": 前回と同じ全体中央値（比較用）
AGE_IMPUTATION = "family"
age_median = train["Age"].median()
if AGE_IMPUTATION == "family":
    from titanic_age import prepare_ages
    age_audit, family_edges = prepare_ages(train, test)
    age_by_id = age_audit.set_index("PassengerId")["AgeFilled"]
    age_audit.to_csv(OUT_DIR / "age_imputation_audit.csv", index=False)
    family_edges.to_csv(OUT_DIR / "family_edges.csv", index=False)
    display(age_audit["AgeMethod"].value_counts())
elif AGE_IMPUTATION != "median":
    raise ValueError("AGE_IMPUTATIONはfamilyまたはmedianを指定してください")
fare_median = train["Fare"].median()

# trainで乗船港別の人数を集計（欠損港は集計しない）
embarked_counts = train["Embarked"].value_counts(dropna=True)
display(embarked_counts.rename_axis("Embarked").rename("EmbarkedCount").to_frame())


def make_features(df):
    assert df["Sex"].isin(["female", "male"]).all()
    assert df["Pclass"].isin([1, 2, 3]).all()
    out = pd.DataFrame(index=df.index)
    out["Female"] = df["Sex"].map({"female": 1, "male": 0})
    if AGE_IMPUTATION == "family":
        out["AgeFilled"] = df["PassengerId"].map(age_by_id)
    else:
        out["AgeFilled"] = df["Age"].fillna(age_median)
    out["Class2"] = (df["Pclass"] == 2).astype(int)
    out["Class3"] = (df["Pclass"] == 3).astype(int)
    out["Fare10"] = df["Fare"].fillna(fare_median) / 10
    out["FamilyCount"] = df["SibSp"] + df["Parch"]
    out["Alone"] = (out["FamilyCount"] == 0).astype(int)
    out["Child"] = (out["AgeFilled"] < 16).astype(int)
    out["EmbarkedCount"] = df["Embarked"].map(embarked_counts).fillna(0)
    return out.astype(float)

base_features = ["Female", "AgeFilled", "Class2", "Class3"]
extra_features = ["FamilyCount"]  # 前回の仮説に合わせる
choices = ["Fare10", "FamilyCount", "Alone", "Child", "EmbarkedCount"]
assert extra_features and set(extra_features) <= set(choices)
selected_features = base_features + extra_features
assert len(set(selected_features)) == len(selected_features)
X_train = make_features(train)[selected_features]
X_test = make_features(test)[selected_features]
y = train["Survived"].astype(int)
assert X_train.columns.equals(X_test.columns)
assert np.isfinite(X_train.to_numpy()).all()
assert np.isfinite(X_test.to_numpy()).all()
print("説明変数:", selected_features)
print("年齢補完方法:", AGE_IMPUTATION, "運賃の補完値:", fare_median)
display(X_test.head())


X_train_ols = sm.add_constant(X_train, has_constant="add")
X_test_ols = sm.add_constant(X_test, has_constant="add")
X_test_ols = X_test_ols[X_train_ols.columns]
assert np.linalg.matrix_rank(X_train_ols) == X_train_ols.shape[1]
ols = sm.OLS(y.astype(float), X_train_ols).fit(cov_type="HC3")
ols_raw = ols.predict(X_test_ols)
THRESHOLD = 0.5
ols_label = (ols_raw >= THRESHOLD).astype(int)

# 先頭の乗客について、掛け算の合計とpredictの結果を照合
contributions = X_test_ols.iloc[0] * ols.params
display(pd.DataFrame({"入力": X_test_ols.iloc[0], "係数": ols.params,
                      "予測への寄与": contributions}))
print("手計算の合計:", contributions.sum(), "predict:", ols_raw.iloc[0])
assert np.isclose(contributions.sum(), ols_raw.iloc[0])
print("0〜1の範囲外:", int(((ols_raw < 0) | (ols_raw > 1)).sum()))


tree = DecisionTreeClassifier(max_depth=2, random_state=55)
tree.fit(X_train, y)
survived_column = list(tree.classes_).index(1)
tree_prob = tree.predict_proba(X_test)[:, survived_column]
tree_label = tree.predict(X_test).astype(int)
preview = pd.DataFrame({
    "PassengerId": test["PassengerId"],
    "OLS_raw": ols_raw, "OLS_label": ols_label,
    "Tree_survival_share": tree_prob, "Tree_label": tree_label,
})
display(preview.head(10).round(4))
print("2モデルの予測が異なる人数:", int((ols_label.to_numpy() != tree_label).sum()))
# これは確認用。Kaggleには提出しません。
preview.to_csv(OUT_DIR / "prediction_preview.csv", index=False)


train_accuracy = {
    "OLS": accuracy_score(y, (ols.predict(X_train_ols) >= THRESHOLD).astype(int)),
    "Tree": accuracy_score(y, tree.predict(X_train)),
}
for name, score in train_accuracy.items():
    print(f"{name} 学習データ上の正解率: {score:.4f} ({score:.2%})")


def save_submission(labels, filename):
    labels = np.asarray(labels)
    assert labels.shape == (len(test),)
    assert np.isfinite(labels).all() and np.isin(labels, [0, 1]).all()
    submission = pd.DataFrame({
        "PassengerId": test["PassengerId"].to_numpy(),
        "Survived": labels.astype(int),
    })
    path = OUT_DIR / filename
    submission.to_csv(path, index=False)
    check = pd.read_csv(path)
    assert list(check.columns) == ["PassengerId", "Survived"]
    assert len(check) == 418 and not check.isna().any().any()
    assert check["PassengerId"].is_unique
    assert np.array_equal(check["PassengerId"], test["PassengerId"])
    assert check["Survived"].isin([0, 1]).all()
    assert pd.api.types.is_integer_dtype(check["Survived"])
    print("提出ファイル:", path.resolve())
    display(check.head())
    return path

ols_path = save_submission(ols_label, "submission_ols.csv")
tree_path = save_submission(tree_label, "submission_tree.csv")
