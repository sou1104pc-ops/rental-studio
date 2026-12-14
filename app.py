from typing import Optional, Tuple
import re
import json
import os
import unicodedata
import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from datetime import datetime
import io
import uuid
from datetime import date, timedelta
import occupancy as occ
import card_expense as ce
import bank_report

# ─── ストレージ設定（Supabase優先、なければローカルJSON）─────────────────────
DATA_DIR     = os.path.join(os.path.dirname(__file__), "data")
os.makedirs(DATA_DIR, exist_ok=True)
REGISTRY_PATH = os.path.join(DATA_DIR, "tenants.json")

# ─── 会社（テナント）ごとのデータ分離 ─────────────────────────────────────────
# ログイン機能（st.login）を設定すると、会社ごとにデータを分けて複数の会社で使える。
# ログイン導入前からのデータは LEGACY_TENANT としてそのままのキー・ファイルで扱う。
LEGACY_TENANT = "default"
LEGACY_DEFAULT_STORES = ["元町駅前店", "加古川駅前店", "加古川今福店"]


def _tenant() -> str:
    return st.session_state.get("_tenant_id") or LEGACY_TENANT


def _is_legacy() -> bool:
    return _tenant() == LEGACY_TENANT


def _k(name: str) -> str:
    """Supabase app_storage のキー。会社ごとに接頭辞を付ける。"""
    return name if _is_legacy() else f"t:{_tenant()}:{name}"


def _data_path(name: str) -> str:
    d = DATA_DIR if _is_legacy() else os.path.join(DATA_DIR, "tenants", _tenant())
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, name)


def default_stores() -> list:
    return list(LEGACY_DEFAULT_STORES) if _is_legacy() else []

DATETIME_COLS = ["利用日", "支払日", "未入金確定日"]

# ─── 入金ステータス ──────────────────────────────────────────────────────────
BAD_DEBT_STATUS = "未入金確定"          # 回収不能として売上から除外するステータス
PAID_STATUSES   = ("入金済み", "金額不一致")
DEPOSIT_STATUS_OPTIONS = ["入金済み", "金額不一致", "未入金", "未入金（督促済み）", BAD_DEBT_STATUS]
DEPOSIT_EXTRA_COLS = {          # 既存データに無ければこの初期値で補完する列
    "未入金確定日":   None,
    "未入金確定理由": "",
}

def _safe_int(v, default=0):
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return default

def _use_supabase() -> bool:
    try:
        url = st.secrets.get("supabase", {}).get("url", "")
        if not (url.startswith("https://") and "supabase.co" in url):
            return False
        # 実際に接続できるか確認（キャッシュ済みの結果を使用）
        return _supabase_available()
    except Exception:
        return False

@st.cache_resource
def _supabase_available() -> bool:
    """Supabaseへの接続を試み、成功すればTrue"""
    try:
        from supabase import create_client
        sb = create_client(st.secrets["supabase"]["url"], st.secrets["supabase"]["key"])
        sb.table("app_storage").select("key").limit(1).execute()
        return True
    except Exception:
        return False

@st.cache_resource
def _get_supabase():
    from supabase import create_client
    return create_client(st.secrets["supabase"]["url"], st.secrets["supabase"]["key"])


# ─── DataFrame ⇔ レコード変換 ─────────────────────────────────────────────────
def _df_to_records(df: pd.DataFrame) -> list:
    d = df.copy()
    for col in DATETIME_COLS:
        if col in d.columns:
            d[col] = d[col].apply(lambda v: v.isoformat() if pd.notna(v) else None)
    return json.loads(d.to_json(orient="records", force_ascii=False))


def _records_to_df(records: list) -> pd.DataFrame:
    if not records:
        return pd.DataFrame()
    df = pd.DataFrame(records)
    for col in DATETIME_COLS:
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce")
    if "確認済み" in df.columns:
        df["確認済み"] = df["確認済み"].astype(bool)
    return df


def _df_to_json(df: pd.DataFrame) -> str:
    return json.dumps(_df_to_records(df), ensure_ascii=False)


def _json_to_df(path: str) -> pd.DataFrame:
    if not os.path.exists(path):
        return pd.DataFrame()
    with open(path, encoding="utf-8") as f:
        records = json.load(f)
    return _records_to_df(records)


# ─── 保存・読込（Supabase / ローカル自動切替）────────────────────────────────
def _save_local(config: dict):
    with open(_data_path("master_data.json"),  "w", encoding="utf-8") as f:
        f.write(_df_to_json(st.session_state.master_data))
    with open(_data_path("invoice_data.json"), "w", encoding="utf-8") as f:
        f.write(_df_to_json(st.session_state.invoice_data))
    with open(_data_path("expense_data.json"), "w", encoding="utf-8") as f:
        f.write(_df_to_json(st.session_state.get("expense_data", pd.DataFrame())))
    with open(_data_path("config.json"), "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)


# ─── 複数人で同時に使うための保護 ──────────────────────────────────────────────
# app_storage の "rev" 行に保存回数（版番号）を持たせる。
# ・画面を操作するたびに版番号を確認し、ほかの人が保存していたら最新データを読み込み直す
# ・保存時は「読み込んだ版番号のままなら +1 する」を1回の更新で行い（比較して更新）、
#   その間に別の人が保存していたら上書きせずに中止する
# これで、古いデータを持った画面が他の人の変更を丸ごと消してしまうことを防ぐ。
_CACHE_KEYS = ["_all_data", "_confirmed_data", "_total_records", "_pending_count",
               "_bad_debt_count", "_bad_debt_amount"]


def _remote_rev(sb) -> int:
    rows = sb.table("app_storage").select("value").eq("key", _k("rev")).execute().data
    return int((rows[0].get("value") or {}).get("n", 0)) if rows else 0


def _claim_rev(sb) -> bool:
    """読み込んだ版のままなら版番号を +1 して True。ほかの人が先に保存していたら False。"""
    old = st.session_state.get("_loaded_rev")
    if old is None:            # 読み込みに失敗した画面からは保存させない
        return False
    new = old + 1
    if old == 0:
        if sb.table("app_storage").select("key").eq("key", _k("rev")).execute().data:
            return False
        sb.table("app_storage").insert({"key": _k("rev"), "value": {"n": new}}).execute()
    else:
        res = (sb.table("app_storage").update({"value": {"n": new}})
               .eq("key", _k("rev")).eq("value->>n", str(old)).execute())
        if not res.data:
            return False
    st.session_state._loaded_rev = new
    return True


def _reload_state():
    """手元のデータを捨てて、保存されている最新データを読み込み直す。"""
    for k in ["state_loaded"] + _CACHE_KEYS:
        st.session_state.pop(k, None)
    init_session()


def refresh_if_stale():
    """ほかの人が保存していたら、この画面のデータを最新にする（毎回の操作の最初に呼ぶ）。"""
    st.session_state._refreshed_this_run = False
    if "state_loaded" not in st.session_state or not _use_supabase():
        return
    try:
        rev = _remote_rev(_get_supabase())
    except Exception:
        return
    if rev != st.session_state.get("_loaded_rev"):
        _reload_state()
        st.session_state._refreshed_this_run = True


def _abort_conflicting_save(reason: str):
    """保存を中止し、最新データを読み込み直して画面を描き直す。"""
    st.session_state._save_conflict_msg = reason
    _reload_state()
    st.rerun()


def save_state():
    config = {
        "stores":         st.session_state.stores,
        "platform_fees":  st.session_state.platform_fees,
        "fixed_costs":    st.session_state.fixed_costs,
        "business_costs": st.session_state.business_costs,
        "store_mapping":  st.session_state.store_mapping,
        "csv_formats":    st.session_state.get("csv_formats", {}),
        "calendar":       st.session_state.get("calendar", {}),
        "card_formats":   st.session_state.get("card_formats", {}),
        "expense_rules":  st.session_state.get("expense_rules", []),
        "expense_deleted_ids": st.session_state.get("expense_deleted_ids", []),
    }
    conflict = ("ほかの人が先にデータを更新したため、今の操作は保存しませんでした。"
                "最新のデータを読み込み直したので、もう一度操作してください。")
    if _use_supabase():
        if st.session_state.get("_refreshed_this_run"):
            # この操作の直前に最新データへ入れ替わっている＝古い画面を見て押された操作
            _abort_conflicting_save(conflict)
        try:
            sb = _get_supabase()
            claimed = _claim_rev(sb)
        except Exception as e:
            st.error(f"保存できませんでした（{type(e).__name__}: {e}）。時間をおいてもう一度試してください。")
            st.stop()
        if not claimed:
            _abort_conflicting_save(conflict)
        try:
            sb.table("app_storage").upsert({"key": _k("master_data"),  "value": _df_to_records(st.session_state.master_data)}).execute()
            sb.table("app_storage").upsert({"key": _k("invoice_data"), "value": _df_to_records(st.session_state.invoice_data)}).execute()
            sb.table("app_storage").upsert({"key": _k("expense_data"), "value": _df_to_records(st.session_state.get("expense_data", pd.DataFrame()))}).execute()
            sb.table("app_storage").upsert({"key": _k("config"),       "value": config}).execute()
        except Exception as e:
            _save_local(config)
            st.error(f"保存に失敗しました（{type(e).__name__}: {e}）。最新のデータを確認してください。")
    # 常にローカルにもバックアップ保存
    _save_local(config)


def _load_local() -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    master  = _json_to_df(_data_path("master_data.json"))
    invoice = _json_to_df(_data_path("invoice_data.json"))
    cfg = {}
    if os.path.exists(_data_path("config.json")):
        with open(_data_path("config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    return master, invoice, cfg


def load_state():
    if "state_loaded" in st.session_state:
        return
    if _use_supabase():
        try:
            sb = _get_supabase()
            names = ["master_data", "invoice_data", "expense_data", "config", "rev"]
            raw = sb.table("app_storage").select("key, value").in_("key", [_k(n) for n in names]).execute().data
            by_key = {r["key"]: r["value"] for r in raw}
            rows = {n: by_key.get(_k(n)) for n in names}   # 自分の会社のデータだけを読む
            master  = _records_to_df(rows.get("master_data") or [])
            invoice = _records_to_df(rows.get("invoice_data") or [])
            cfg = rows.get("config") or {}
            st.session_state._loaded_rev  = int((rows.get("rev") or {}).get("n", 0))
            st.session_state.expense_data = _records_to_df(rows.get("expense_data") or [])
            st.session_state.master_data  = master
            st.session_state.invoice_data = invoice
            st.session_state._storage_mode = f"Supabase (master={len(master)}, invoice={len(invoice)})"
        except Exception as e:
            st.session_state.master_data, st.session_state.invoice_data, cfg = _load_local()
            st.session_state.expense_data = _json_to_df(_data_path("expense_data.json"))
            st.session_state._loaded_rev = None   # 本番データを読めていないので、この画面からは保存させない
            st.session_state._storage_mode = f"ローカル (Supabaseエラー: {e})"
    else:
        st.session_state.master_data, st.session_state.invoice_data, cfg = _load_local()
        st.session_state.expense_data = _json_to_df(_data_path("expense_data.json"))
        st.session_state._storage_mode = "ローカル (Supabase未設定)"
    st.session_state.stores         = cfg.get("stores",         default_stores())
    # 既存の保存値を優先しつつ、新しく追加した媒体はデフォルト率で補完する
    st.session_state.platform_fees  = {**DEFAULT_PLATFORM_FEES, **cfg.get("platform_fees", {})}
    st.session_state.fixed_costs    = cfg.get("fixed_costs",    {})
    st.session_state.business_costs = cfg.get("business_costs", {})
    st.session_state.store_mapping  = cfg.get("store_mapping",  {})
    st.session_state.csv_formats    = cfg.get("csv_formats",    {})   # 手動登録したCSV列マッピング
    st.session_state.calendar       = cfg.get("calendar",       {})   # Googleカレンダー連携（稼働率）
    st.session_state.card_formats   = cfg.get("card_formats",   {})   # クレジットカードCSVの列割り当て
    st.session_state.expense_rules  = cfg.get("expense_rules",  [])   # 利用先キーワード → 科目・店舗・除外
    st.session_state.expense_deleted_ids = cfg.get("expense_deleted_ids", [])  # 削除した明細（再取込で戻さない）
    # upnow を手動登録したときに入った仮の料率30%は、実際の料率（6.48%＋1件99円）に置きかえる
    if float(st.session_state.platform_fees.get("upnow", 0) or 0) == 30.0:
        st.session_state.platform_fees["upnow"] = DEFAULT_PLATFORM_FEES["upnow"]
    # 手取りが実売上より大きい行（日付が手取りに入った等）は計算し直して表示する
    st.session_state.master_data, n_fixed = repair_impossible_net(st.session_state.master_data)
    st.session_state._net_repaired = n_fixed
    st.session_state.state_loaded  = True

st.set_page_config(
    page_title="レンタルスタジオ 売上管理",
    page_icon="🏢",
    layout="wide",
    initial_sidebar_state="expanded",
)

PLATFORMS = ["よやクル", "インスタベース", "スペースマーケット", "よやっぴん", "カシカシ", "upnow"]

DEFAULT_PLATFORM_FEES = {
    "よやクル":         10.0,
    "インスタベース":   30.0,
    "スペースマーケット": 30.0,
    "よやっぴん":       30.0,   # ← 実際の料率は「設定 → 手数料設定」で変更してください
    "カシカシ":         25.0,   # CSVの「手数料率」列より（オーナー収益列があればそちらを優先）
    "upnow":            6.48,   # サイト手数料2.98% ＋ 決済手数料3.5%（このほか1件ごとに99円）
}

# 料率とは別に、予約1件ごとにかかる固定の手数料（円）
PLATFORM_FIXED_FEES = {
    "upnow": 99,
}

# ─── プラットフォーム自動検出スキーマ ──────────────────────────────────────────
PLATFORM_SCHEMAS = {
    "よやクル": {
        "signature":      ["決済元金", "決済ID", "割引金額"],
        "date":           "決済日時（データ入力用）",   # 支払日（年付き）
        "usage_date":     "利用日時",                  # 利用日（MM/DD形式）
        "store":          "スペース名",
        "amount":         "決済元金",
        "refund":         "返金額",
        "discount":       "割引金額",
        "booking_id":     "決済ID",
        "customer":       "HN",
        "net_amount":     None,
        "payment_method": "決済方法",
        "bank_transfer_keywords": ["オフライン決済"],   # 手動確認が必要な決済方法
    },
    "インスタベース": {
        "signature":      ["予約金額 (税込)", "支払金額 (税込)", "予約者名"],
        "date":           "利用開始日時",
        "usage_date":     "利用開始日時",
        "store":          "施設名",
        "amount":         "予約金額 (税込)",
        "refund":         None,
        "discount":       None,
        "booking_id":     "予約ID",
        "customer":       "予約者名",
        "net_amount":     "支払金額 (税込)",
        "payment_method": "決済方法",
        "bank_transfer_keywords": [],
    },
    "スペースマーケット": {
        "signature":      ["成約金額", "振込予定金額", "ゲスト名"],
        "date":           "実施日",
        "usage_date":     "実施日",
        "store":          "施設名",
        "amount":         "成約金額",
        "refund":         None,
        "discount":       None,
        "booking_id":     "予約ID",
        "customer":       "ゲスト名",
        "net_amount":     "振込予定金額",
        "payment_method": "お支払い方法",
        "bank_transfer_keywords": [],
    },
    "カシカシ": {
        # 予約一覧CSV（kashikashi_booking_list_*.csv）
        "signature":      ["利用料", "オーナー収益", "利用日時"],
        "date":           None,
        "usage_date":     "利用日時",                  # 「2026年9月22日(火) 14:00 〜 15:00」
        "store":          "スペース名",
        "amount":         "利用料",
        "refund":         None,
        "discount":       None,
        "booking_id":     "予約ID",
        "customer":       "利用者名",
        "net_amount":     "オーナー収益",
        "payment_method": None,
        "status":         "ステータス",
        "cancel_fee":     "キャンセル料",              # キャンセル行はキャンセル料を売上とする
        "bank_transfer_keywords": [],
    },
    "upnow": {
        # 売上実績CSV（Shift-JIS）。手取りの列は無いので、料率＋1件99円で計算する。
        # ※「振込予定日」は「2026年12月末」のような日付なので、手取りに使ってはいけない
        "signature":      ["予約金額", "振込予定日", "スペースID"],
        "date":           "予約成立日",
        "usage_date":     "利用開始日",
        "store":          "スペース名",
        "amount":         "予約金額",
        "refund":         None,
        "discount":       None,
        "booking_id":     "予約ID",
        "customer":       "ゲスト名",
        "net_amount":     None,
        "payment_method": "支払い方法",
        "bank_transfer_keywords": [],
    },
}

# よやっぴん・カシカシなど、CSV書式が未登録の媒体は
# 「データ取込」画面の列マッピングで登録すると、この形式で config に保存され
# 以降は自動判別される（保存先: config.json の csv_formats）
SCHEMA_FIELDS = [
    ("usage_date",     "利用日",       True),
    ("date",           "支払日・決済日", False),
    ("store",          "店舗名（スペース名）", True),
    ("amount",         "売上金額",     True),
    ("net_amount",     "手取り（振込額）", False),
    ("refund",         "返金額",       False),
    ("discount",       "割引額",       False),
    ("booking_id",     "予約ID",       False),
    ("customer",       "顧客名",       False),
    ("payment_method", "決済方法",     False),
]


def custom_schemas() -> dict:
    return st.session_state.get("csv_formats", {}) or {}


def get_schema(platform: str) -> Optional[dict]:
    """組込みスキーマ → 手動登録スキーマ の順で解決する"""
    return PLATFORM_SCHEMAS.get(platform) or custom_schemas().get(platform)


def all_platforms() -> list:
    """組込み媒体＋手動登録した媒体（重複なし・PLATFORMS優先順）"""
    return PLATFORMS + [p for p in custom_schemas() if p not in PLATFORMS]

# 去年1月〜来年12月（例: 2026年なら 2025-01〜2027-12）。来年の固定費・経費も先に入れられるようにする
MONTH_OPTIONS = (
    pd.date_range(
        start=f"{datetime.now().year - 1}-01",
        periods=36, freq="ME",
    ).strftime("%Y-%m").tolist()
)
_THIS_MONTH = datetime.now().strftime("%Y-%m")
MONTH_DEFAULT_INDEX = MONTH_OPTIONS.index(_THIS_MONTH) if _THIS_MONTH in MONTH_OPTIONS else 0


def copy_target_months(base_month: str) -> list:
    """「同じ金額を他の月にもコピー」で選べる月（選んだ月以外）"""
    return [m for m in MONTH_OPTIONS if m != base_month]


def _select_year_months(state_key: str, base_month: str, year: str):
    """「〇年の全12か月を選ぶ」ボタン用（on_click で呼ぶ）"""
    cur = set(st.session_state.get(state_key, []))
    cur |= {m for m in copy_target_months(base_month) if m.startswith(year)}
    st.session_state[state_key] = sorted(cur)


def ensure_deposit_cols(df: pd.DataFrame) -> pd.DataFrame:
    """入金管理用の列（入金額・入金ステータス・未入金確定日・未入金確定理由）を補完する。
    既存データを壊さず、無い列だけデフォルト値で足す。"""
    if df is None or df.empty:
        return df
    if "入金額" not in df.columns:
        df["入金額"] = df.apply(lambda r: r["実売上"] if r.get("確認済み", False) else 0.0, axis=1)
    if "入金ステータス" not in df.columns:
        df["入金ステータス"] = df.apply(
            lambda r: "入金済み" if r.get("確認済み", False) else "未入金", axis=1
        )
    for col, default in DEPOSIT_EXTRA_COLS.items():
        if col not in df.columns:
            df[col] = pd.NaT if col in DATETIME_COLS else default
    return df


def is_bad_debt(df: pd.DataFrame) -> pd.Series:
    """未入金確定（貸倒）行を示すブールSeries。"""
    if df is None or df.empty or "入金ステータス" not in df.columns:
        return pd.Series([], dtype=bool) if df is None or df.empty else pd.Series(False, index=df.index)
    return df["入金ステータス"].fillna("") == BAD_DEBT_STATUS


def looks_like_dates(series: pd.Series) -> bool:
    """金額の列のはずなのに「2026年12月末」「2026/12/31」のような日付が入っているか"""
    vals = series.dropna().astype(str).apply(lambda v: unicodedata.normalize("NFKC", v).strip())
    vals = vals[vals != ""]
    if vals.empty:
        return False
    date_like = vals.str.contains(r"\d{4}\s*[年/\-]\s*\d{1,2}", regex=True)
    return bool(date_like.mean() >= 0.5)


def calc_fee(platform: str, 実売上: pd.Series) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """手取りの列が無い媒体の手数料を、料率（％）＋1件ごとの固定額で計算する。
    戻り値: (手数料, 手取り, 手数料率)"""
    fee_rate = float(st.session_state.platform_fees.get(platform, DEFAULT_PLATFORM_FEES.get(platform, 30.0)))
    fixed    = float(PLATFORM_FIXED_FEES.get(platform, 0))
    実売上   = pd.to_numeric(実売上, errors="coerce").fillna(0)
    手数料   = 実売上 * fee_rate / 100
    if fixed:
        # 固定額は売上がある予約だけにかける（手取りがマイナスにならないようにする）
        手数料 = (手数料 + fixed).where(実売上 > 0, 手数料).clip(upper=実売上.clip(lower=0))
    手取り   = 実売上 - 手数料
    手数料率 = (手数料 / 実売上.replace(0, pd.NA) * 100).fillna(fee_rate).astype(float).round(1)
    return 手数料, 手取り, 手数料率


def repair_impossible_net(master: pd.DataFrame) -> Tuple[pd.DataFrame, int]:
    """CSVで取り込んだ行のうち、手取りが実売上より大きい（ありえない）行を計算し直す。
    以前、upnow の「振込予定日（2026年12月末）」が手取り 202,612円として入った件の修正用。"""
    need = {"手取り", "実売上", "プラットフォーム"}
    if master is None or master.empty or not need.issubset(master.columns):
        return master, 0
    手取り = pd.to_numeric(master["手取り"], errors="coerce")
    実売上 = pd.to_numeric(master["実売上"], errors="coerce")
    bad = (手取り > 実売上 + 1) & (実売上 >= 0)
    if "データ種別" in master.columns:
        bad &= master["データ種別"].astype(str).eq("CSV")
    if not bad.any():
        return master, 0
    master = master.copy()
    for c in ["手数料", "手取り", "手数料率"]:
        if c in master.columns:
            master[c] = pd.to_numeric(master[c], errors="coerce").astype(float)
    for plat in master.loc[bad, "プラットフォーム"].astype(str).unique():
        rows = bad & master["プラットフォーム"].astype(str).eq(plat)
        手数料, 手取り_new, 率 = calc_fee(plat, master.loc[rows, "実売上"])
        master.loc[rows, "手数料"]   = 手数料.values
        master.loc[rows, "手取り"]   = 手取り_new.values
        if "手数料率" in master.columns:
            master.loc[rows, "手数料率"] = 率.values
    return master, int(bad.sum())


# ─── セッション初期化 ────────────────────────────────────────────────────────
def init_session():
    # まずファイルから復元を試みる
    load_state()
    # ファイルがなかった項目だけデフォルト値をセット
    defaults = {
        "stores":         default_stores(),
        "platform_fees":  dict(DEFAULT_PLATFORM_FEES),
        "fixed_costs":    {},
        "business_costs": {},   # 事業全体の経費（店舗に紐づかない）
        "master_data":    pd.DataFrame(),
        "invoice_data":   pd.DataFrame(),
        "store_mapping":  {},
        "csv_formats":    {},
        "calendar":       {},
        "expense_data":   pd.DataFrame(),
        "card_formats":   {},
        "expense_rules":  [],
        "expense_deleted_ids": [],
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val
    # 既存データにも入金管理用の列を必ず用意しておく（過去データはそのまま保持）
    st.session_state.master_data  = ensure_deposit_cols(st.session_state.master_data)
    st.session_state.invoice_data = ensure_deposit_cols(st.session_state.invoice_data)


# ─── ログイン・会社の振り分け ───────────────────────────────────────────────
# secrets に [auth]（Googleログイン設定）があればログイン必須・会社ごとにデータを分ける。
# なければ従来どおりログインなしで既存データ（LEGACY_TENANT）を使う。
def auth_enabled() -> bool:
    try:
        return bool(st.secrets.get("auth", {}).get("client_id"))
    except Exception:
        return False


def admin_emails() -> list:
    try:
        return [str(e).strip().lower() for e in st.secrets.get("app", {}).get("admins", [])]
    except Exception:
        return []


def _current_email() -> str:
    return str(getattr(st.user, "email", "") or "").strip().lower()


def is_admin() -> bool:
    return auth_enabled() and _current_email() in admin_emails()


def load_registry() -> dict:
    """会社一覧 {tenant_id: {"name", "members": [email], "disabled"}}。
    初回は既存データの会社を管理者が使える状態で作る。"""
    reg = None
    if _use_supabase():
        rows = _get_supabase().table("app_storage").select("value").eq("key", "tenants").execute().data
        reg = rows[0]["value"] if rows else None
    elif os.path.exists(REGISTRY_PATH):
        with open(REGISTRY_PATH, encoding="utf-8") as f:
            reg = json.load(f)
    if not reg:
        reg = {LEGACY_TENANT: {"name": "合同会社ScalePro", "members": admin_emails(), "disabled": False}}
        save_registry(reg)
    return reg


def save_registry(reg: dict):
    if _use_supabase():
        _get_supabase().table("app_storage").upsert({"key": "tenants", "value": reg}).execute()
    else:
        with open(REGISTRY_PATH, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=2)


def _switch_tenant(tenant_id: str, name: str):
    """会社が変わったら、前の会社のデータを画面から完全に消してから切り替える。"""
    if st.session_state.get("_tenant_id") != tenant_id:
        for k in list(st.session_state.keys()):
            if k != "_tenant_pick":
                del st.session_state[k]
        st.session_state._tenant_id = tenant_id
    st.session_state._tenant_name = name


def _parse_emails(text: str) -> list:
    out = []
    for e in re.split(r"[\s,、]+", text or ""):
        e = e.strip().lower()
        if e and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e) and e not in out:
            out.append(e)
    return out


def render_admin():
    """管理者用：会社と利用者（メールアドレス）の登録。"""
    st.title("🛠 利用者管理")
    st.caption("会社と、その会社を使える人（Googleアカウントのメールアドレス）を登録します。"
               "会社ごとにデータは完全に分かれていて、ほかの会社からは見えません。")
    reg = load_registry()

    st.subheader("➕ 会社を追加")
    with st.form("admin_add_tenant", clear_on_submit=True):
        name = st.text_input("会社名")
        members = st.text_area("使う人のメールアドレス（1行に1人）",
                               placeholder="taro@example.com\nhanako@example.com")
        if st.form_submit_button("会社を追加"):
            emails = _parse_emails(members)
            if not name.strip() or not emails:
                st.error("会社名と、正しい形式のメールアドレスを1つ以上入力してください")
            else:
                reg[uuid.uuid4().hex[:10]] = {"name": name.strip(), "members": emails, "disabled": False}
                save_registry(reg)
                st.success(f"✅ 「{name.strip()}」を追加しました。登録したメールアドレスのGoogleアカウントでログインすると使えます。")

    st.subheader("登録済みの会社")
    for tid, t in sorted(reg.items(), key=lambda kv: kv[1].get("name", "")):
        label = f"{'🚫 ' if t.get('disabled') else ''}{t.get('name', '')}（{len(t.get('members', []))} 人）"
        with st.expander(label):
            with st.form(f"admin_edit_{tid}"):
                n = st.text_input("会社名", value=t.get("name", ""))
                m = st.text_area("使う人のメールアドレス（1行に1人）", value="\n".join(t.get("members", [])))
                d = st.checkbox("利用停止（ログインしても使えなくする。データは残ります）",
                                value=bool(t.get("disabled")))
                if st.form_submit_button("保存"):
                    emails = _parse_emails(m)
                    if not n.strip():
                        st.error("会社名を入力してください")
                    else:
                        reg[tid] = {**t, "name": n.strip(), "members": emails, "disabled": d}
                        save_registry(reg)
                        st.success("✅ 保存しました")
                        st.rerun()


def resolve_tenant():
    if not auth_enabled():
        _switch_tenant(LEGACY_TENANT, "合同会社ScalePro")
        return
    if not st.user.is_logged_in:
        st.title("🏢 貸しスペース 売上管理")
        st.write("ご利用にはログインが必要です。")
        if st.button("Googleアカウントでログイン", type="primary"):
            st.login()
        st.stop()
    email = _current_email()
    reg = load_registry()
    mine = {tid: t for tid, t in reg.items()
            if not t.get("disabled") and email in [m.strip().lower() for m in t.get("members", [])]}
    if not mine:
        if is_admin():          # 管理者は会社に属していなくても利用者管理だけは使える
            with st.sidebar:
                st.caption(f"👤 {email}")
                if st.button("ログアウト"):
                    st.logout()
            render_admin()
            st.stop()
        st.title("🏢 貸しスペース 売上管理")
        st.warning(f"{email} はまだ利用登録されていません。管理者に登録を依頼してください。")
        if st.button("ログアウト"):
            st.logout()
        st.stop()
    ids = sorted(mine, key=lambda t: mine[t]["name"])
    tid = ids[0]
    if len(ids) > 1:
        tid = st.sidebar.selectbox("会社", ids, format_func=lambda t: mine[t]["name"], key="_tenant_pick")
    _switch_tenant(tid, mine[tid]["name"])


resolve_tenant()


refresh_if_stale()
init_session()
if st.session_state.get("_save_conflict_msg"):
    st.warning(st.session_state.pop("_save_conflict_msg"))
elif st.session_state.get("_refreshed_this_run"):
    st.toast("ほかの人の更新を読み込みました")


# ─── ヘルパー ────────────────────────────────────────────────────────────────
def parse_amount(series: pd.Series) -> pd.Series:
    """¥記号・カンマ・「円」などを除去して数値に変換（半角・全角どちらも対応）"""
    return pd.to_numeric(
        series.astype(str)
              # 新しい pandas では空欄が astype(str) 後も NaN のまま残るので str() で文字列にする
              .apply(lambda v: unicodedata.normalize("NFKC", str(v)))
              .str.replace(r"[^\d.\-]", "", regex=True)   # ¥ , 円 空白 などを除去
              .replace({"": None, "-": None, ".": None}),
        errors="coerce",
    )


def parse_yoyakuru_usage_date(usage_series: pd.Series,
                               payment_series: pd.Series) -> pd.Series:
    """よやクルの利用日時 "MM/DD (曜) HH:MM〜HH:MM" を年付き日付に変換"""
    results = []
    for usage, payment in zip(usage_series, payment_series):
        try:
            m = re.match(r"(\d{1,2})/(\d{1,2})", str(usage))
            if m and pd.notna(payment):
                month, day = int(m.group(1)), int(m.group(2))
                year = payment.year
                # 支払い月より利用月が早い場合は翌年（例：12月支払→1月利用）
                if payment.month - month > 6:
                    year += 1
                results.append(pd.Timestamp(year=year, month=month, day=day))
            else:
                results.append(pd.NaT)
        except Exception:
            results.append(pd.NaT)
    return pd.Series(results, index=usage_series.index)


def _clean_key(s: str) -> str:
    """比較用にNFKC正規化し、全角/半角/ゼロ幅も含めた全空白を除去した小文字キーを返す。"""
    s = unicodedata.normalize("NFKC", str(s))
    s = re.sub(r"[\s​‌‍﻿　]+", "", s)
    return s.lower()


def resolve_store(name: str) -> str:
    """CSV上の店舗名を登録店舗名に正規化する。
    完全一致がなければ、登録店舗名を部分文字列として含む名前（例
    「SPACE NONO for business 元町駅前店」→「元町駅前店」）を自動でマッチさせる。
    全角スペース・不可視文字・全半角の違いも吸収。複数該当時は最も長い登録店舗名を優先。"""
    raw = str(name).strip()
    stores = st.session_state.stores
    if raw in stores:
        return raw
    key = _clean_key(raw)
    for s in sorted(stores, key=len, reverse=True):
        if s and _clean_key(s) in key:
            return s
    return raw


def apply_store_mapping(platform: str, name: str) -> str:
    key = f"{platform}_{name}"
    mapped = st.session_state.store_mapping.get(key)
    return mapped if mapped is not None else resolve_store(name)


def fmt_yen(v):
    return f"¥{v:,.0f}"


def color_profit(v):
    if isinstance(v, (int, float)):
        return "color: #28a745" if v >= 0 else "color: #dc3545"
    return ""


def _rebuild_cache():
    """master_data / invoice_data が変わった時だけ呼ぶ。結合結果をキャッシュ。"""
    md  = st.session_state.master_data
    inv = st.session_state.invoice_data

    all_frames       = [f for f in [md, inv]                  if not f.empty]
    confirmed_frames = [f for f in [md[md["確認済み"] == True] if not md.empty else pd.DataFrame(),
                                    inv[inv["確認済み"] == True] if not inv.empty else pd.DataFrame()]
                        if not f.empty]

    st.session_state._all_data       = pd.concat(all_frames,       ignore_index=True) if all_frames       else pd.DataFrame()
    st.session_state._confirmed_data = pd.concat(confirmed_frames, ignore_index=True) if confirmed_frames else pd.DataFrame()
    # サイドバー用カウントも更新
    alld = st.session_state._all_data
    st.session_state._total_records = len(alld)
    if not alld.empty and "確認済み" in alld.columns:
        bad = is_bad_debt(alld)
        # 未入金確定は「確認待ち」ではないので pending から除外
        st.session_state._pending_count     = int(((~alld["確認済み"]) & (~bad)).sum())
        st.session_state._bad_debt_count     = int(bad.sum())
        st.session_state._bad_debt_amount    = float(alld.loc[bad, "実売上"].sum()) if "実売上" in alld.columns else 0.0
    else:
        st.session_state._pending_count  = 0
        st.session_state._bad_debt_count  = 0
        st.session_state._bad_debt_amount = 0.0


def _normalize_stores(df: pd.DataFrame) -> pd.DataFrame:
    """店舗名を登録店舗名に正規化して返す（取込済み・取込前を問わず常に最新ルールを適用）。
    例「SPACE NONO for business 元町駅前店」→「元町駅前店」。"""
    if df is None or df.empty or "店舗" not in df.columns:
        return df
    df = df.copy()
    df["店舗"] = df["店舗"].astype(str).apply(resolve_store)
    return df


def get_confirmed_data() -> Optional[pd.DataFrame]:
    """確認済みデータ（キャッシュから取得）"""
    if "_confirmed_data" not in st.session_state:
        _rebuild_cache()
    df = _normalize_stores(st.session_state._confirmed_data)
    return df if not df.empty else None


def get_all_data() -> Optional[pd.DataFrame]:
    """全データ（キャッシュから取得）"""
    if "_all_data" not in st.session_state:
        _rebuild_cache()
    df = _normalize_stores(st.session_state._all_data)
    return df if not df.empty else None


def get_bad_debt_data() -> Optional[pd.DataFrame]:
    """未入金確定（貸倒）データを master / invoice 横断で返す。売上には計上しない。"""
    frames = []
    for label, key in (("CSV取込", "master_data"), ("請求書", "invoice_data")):
        df = st.session_state.get(key)
        if df is None or df.empty or "入金ステータス" not in df.columns:
            continue
        sub = df[is_bad_debt(df)].copy()
        if sub.empty:
            continue
        sub["元データ"] = label
        sub["元index"]  = sub.index
        frames.append(sub)
    if not frames:
        return None
    out = _normalize_stores(pd.concat(frames, ignore_index=True))
    return out if not out.empty else None


def set_bad_debt(source_key: str, indices, fix_date, reason: str = "") -> int:
    """指定行を未入金確定にする。データは削除せず、ステータスだけ変更する。
    確認済み=False のままなので売上（確認済みデータ）には計上されない。"""
    df = st.session_state.get(source_key)
    if df is None or df.empty or not len(indices):
        return 0
    df = ensure_deposit_cols(df.copy())
    for idx in indices:
        if idx not in df.index:
            continue
        df.at[idx, "入金ステータス"] = BAD_DEBT_STATUS
        df.at[idx, "確認済み"]       = False       # 売上には計上しない
        df.at[idx, "入金額"]         = 0.0
        df.at[idx, "未入金確定日"]   = pd.Timestamp(fix_date)
        df.at[idx, "未入金確定理由"] = reason
    st.session_state[source_key] = df
    return len(indices)


def unset_bad_debt(source_key: str, indices) -> int:
    """未入金確定を解除して「未入金」に戻す。"""
    df = st.session_state.get(source_key)
    if df is None or df.empty or not len(indices):
        return 0
    df = ensure_deposit_cols(df.copy())
    for idx in indices:
        if idx not in df.index:
            continue
        df.at[idx, "入金ステータス"] = "未入金"
        df.at[idx, "未入金確定日"]   = pd.NaT
        df.at[idx, "未入金確定理由"] = ""
    st.session_state[source_key] = df
    return len(indices)


def bad_debt_label(row) -> str:
    """選択UI用のラベル。請求書番号 or 予約IDで一意に特定できるようにする。"""
    def _v(k):
        v = row.get(k)
        return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip()
    ident = _v("請求書番号") or _v("予約ID") or "（IDなし）"
    return (f"{ident}｜{_v('顧客名') or '（顧客名なし）'}"
            f"｜{_v('店舗')}｜{_v('月')}｜{fmt_yen(row.get('実売上', 0) or 0)}")


def _no_month_mask(df: pd.DataFrame) -> pd.Series:
    """「月」が空（日付が読めなかった）行のブールSeries"""
    return df["月"].isna() | df["月"].astype(str).isin(["", "NaT", "None", "nan"])


def detect_platform(cols: list) -> Optional[str]:
    # 組込みスキーマ → 手動登録スキーマ の順に判定
    for platform, schema in {**PLATFORM_SCHEMAS, **custom_schemas()}.items():
        sig = schema.get("signature") or []
        if sig and all(s in cols for s in sig):
            return platform
    return None


def _col(df: pd.DataFrame, name: Optional[str]) -> Optional[str]:
    """スキーマで指定された列名が実際のCSVにあるときだけ返す"""
    return name if name and name in df.columns else None


def process_csv(df_raw: pd.DataFrame, platform: str) -> Tuple[int, int]:
    """CSVを正規化してmaster_dataにマージ（重複は予約IDでスキップ）"""
    schema = get_schema(platform)
    if schema is None:
        raise ValueError(f"{platform} のCSV形式が未登録です")

    # 末尾の「合計」「小計」行は売上ではないので除外
    is_total = df_raw.astype(str).apply(
        lambda col: col.str.strip().isin(["合計", "総計", "小計"])).any(axis=1)
    df_raw = df_raw[~is_total].reset_index(drop=True)

    # ── 日付処理 ──
    usage_col   = _col(df_raw, schema.get("usage_date"))
    payment_col = _col(df_raw, schema.get("date")) or usage_col

    # 「2026年9月22日(火) 14:00 〜 15:00」のような日本語表記も読めるようにする
    payment_dates = parse_manual_dates(df_raw[payment_col]) if payment_col \
        else pd.Series(pd.NaT, index=df_raw.index)
    # 「MM/DD (曜) HH:MM〜」のように年が無い利用日は支払日から年を補う
    if usage_col and (platform == "よやクル" or schema.get("usage_date_mmdd")):
        usage_dates = parse_yoyakuru_usage_date(df_raw[usage_col], payment_dates)
    elif usage_col:
        usage_dates = parse_manual_dates(df_raw[usage_col])
    else:
        usage_dates = payment_dates
    usage_dates = pd.to_datetime(usage_dates, errors="coerce")

    # ── 金額処理 ──
    売上 = parse_amount(df_raw[schema["amount"]])
    返金 = parse_amount(df_raw[schema["refund"]]).fillna(0).abs() if _col(df_raw, schema.get("refund")) else pd.Series(0, index=df_raw.index)
    割引 = parse_amount(df_raw[schema["discount"]]).fillna(0).abs() if _col(df_raw, schema.get("discount")) else pd.Series(0, index=df_raw.index)
    実売上 = 売上 - 返金 - 割引

    # キャンセル行はキャンセル料だけを売上とする（キャンセル料0なら取込まない）
    status_col = _col(df_raw, schema.get("status"))
    cancel_col = _col(df_raw, schema.get("cancel_fee"))
    if status_col and cancel_col:
        cancelled = df_raw[status_col].astype(str).str.contains("キャンセル", na=False)
        cfee = parse_amount(df_raw[cancel_col]).fillna(0)
        売上   = 売上.where(~cancelled, cfee)
        実売上 = 実売上.where(~cancelled, cfee)
        売上   = 売上.where(~(cancelled & (cfee == 0)))   # → NaN で後段の dropna で除外

    # ── 決済方法 ──
    決済方法 = (
        df_raw[schema["payment_method"]].astype(str)
        if schema.get("payment_method") and schema["payment_method"] in df_raw.columns
        else pd.Series("不明", index=df_raw.index)
    )

    # ── 銀行振込かどうか判定 ──
    keywords = schema.get("bank_transfer_keywords", [])
    is_bank = 決済方法.apply(lambda v: any(k in str(v) for k in keywords)) if keywords else pd.Series(False, index=df_raw.index)

    # ── 手数料計算 ──
    net_col = _col(df_raw, schema.get("net_amount"))
    if net_col and looks_like_dates(df_raw[net_col]):
        # 日付の列が手取りに割り当てられている（例: upnow の「振込予定日」→ 202612円になる）
        st.warning(f"⚠️ 手取りの列「{net_col}」は日付のようなので使わず、手数料率から計算しました。"
                   "設定でCSVの列の割り当てを見直してください。")
        net_col = None
    if net_col:
        手取り   = parse_amount(df_raw[net_col]).fillna(0)
        手数料   = (実売上 - 手取り).clip(lower=0)
        手数料率 = (手数料 / 実売上.replace(0, pd.NA) * 100).fillna(0).round(1)
    else:
        手数料, 手取り, 手数料率 = calc_fee(platform, 実売上)

    店舗 = df_raw[schema["store"]].astype(str).apply(lambda n: apply_store_mapping(platform, n))
    顧客名 = df_raw[schema["customer"]].astype(str) if _col(df_raw, schema.get("customer")) \
        else pd.Series("不明", index=df_raw.index)

    # ── 予約ID（列が無い媒体は内容から重複判定用のIDを生成）──
    if _col(df_raw, schema.get("booking_id")):
        # 合計行などの空欄があると数値列が float になり「123.0」になるので整数表記に戻す
        予約ID = df_raw[schema["booking_id"]].apply(
            lambda v: str(int(v)) if isinstance(v, float) and pd.notna(v) and v.is_integer() else str(v))
    else:
        予約ID = pd.Series(
            [f"{platform}-{d:%Y%m%d}-{s}-{c}-{a:.0f}" if pd.notna(d) and pd.notna(a)
             else f"{platform}-{d}-{s}-{c}-{a}"
             for d, s, c, a in zip(usage_dates, 店舗, 顧客名, 実売上)],
            index=df_raw.index,
        )

    dp = pd.DataFrame({
        "利用日":         usage_dates,
        "支払日":         payment_dates,
        "月":             usage_dates.dt.strftime("%Y-%m"),
        "店舗":           店舗,
        "顧客名":         顧客名,
        "予約ID":         予約ID,
        "決済方法":       決済方法,
        "売上":           売上,
        "割引":           割引,
        "返金":           返金,
        "実売上":         実売上,
        "手数料率":       手数料率,
        "手数料":         手数料,
        "手取り":         手取り,
        "プラットフォーム": platform,
        "データ種別":     "CSV",
        "確認済み":       ~is_bank,   # 銀行振込のみ False
    })

    # 月が取れなかった行は支払日の月で補完
    mask = dp["月"].isna() | (dp["月"] == "NaT")
    dp.loc[mask, "月"] = dp.loc[mask, "支払日"].dt.strftime("%Y-%m")

    dp = dp.dropna(subset=["売上"])

    existing = st.session_state.master_data
    removed = 0
    if not existing.empty and "月" in existing.columns and dp["月"].notna().any():
        # 以前の取込で日付が読めず「月」が空のまま登録された同じ媒体の行（合計行を含む）は
        # 月別の表に出せない壊れたデータなので、正しく読めた今回の取込で置き換える
        stale = (existing["プラットフォーム"] == platform) & _no_month_mask(existing)
        removed = int(stale.sum())
        existing = existing[~stale].reset_index(drop=True)
        st.session_state.master_data = existing
    st.session_state._last_import_removed = removed

    if existing.empty:
        merged = dp
    else:
        merged = pd.concat([existing, dp], ignore_index=True)
        merged = merged.drop_duplicates(subset=["プラットフォーム", "予約ID"], keep="first")

    new_count = len(merged) - len(existing)
    dup_count = len(dp) - new_count
    st.session_state.master_data = merged.reset_index(drop=True)
    return new_count, dup_count


# ─── よやクル 支払いリンク ────────────────────────────────────────────────────
# よやクルの支払いリンク経由の支払い一覧CSV。店舗・利用日の列が無いので、
# 「問い合わせ番号」で取込済みのよやクル予約（決済ID）と突き合わせて補う。
YOYAKURU_LINK_SIGNATURE = ["問い合わせ番号", "支払いID", "お支払い完了日時"]
YOYAKURU_LINK_PREFIX    = "PL-"   # 新規に追加する行の予約ID（支払いIDの前に付ける）


def is_yoyakuru_link_csv(cols: list) -> bool:
    return all(c in cols for c in YOYAKURU_LINK_SIGNATURE)


def prepare_yoyakuru_link(df_raw: pd.DataFrame) -> pd.DataFrame:
    """支払いリンクCSVの各行を、取込済みデータと突き合わせて処理内容を決める。
    処理: 新規追加 / 予約を入金済みに更新 / 計上済みのためスキップ / 支払い済みでないためスキップ"""
    md = st.session_state.master_data
    yk = md[md["プラットフォーム"] == "よやクル"] if not md.empty else md

    def _s(v) -> str:
        return "" if pd.isna(v) else str(v).strip()

    def _num(col: str) -> pd.Series:
        if col not in df_raw.columns:
            return pd.Series(pd.NA, index=df_raw.index)
        return parse_amount(df_raw[col].fillna("").astype(str))

    amounts, refunds, nets = _num("金額").fillna(0), _num("返金額").fillna(0).abs(), _num("利益")

    rows = []
    for k, r in df_raw.iterrows():
        pay_id  = _s(r.get("支払いID"))
        inq     = _s(r.get("問い合わせ番号"))
        if not pay_id and not inq:
            continue
        amount, refund, net = float(amounts[k]), float(refunds[k]), nets[k]
        actual  = amount - refund
        net     = actual if pd.isna(net) else net
        paid_at = parse_manual_dates(pd.Series([r.get("お支払い完了日時")])).iloc[0]
        if pd.isna(paid_at):
            paid_at = parse_manual_dates(pd.Series([r.get("作成日時")])).iloc[0]
        status  = _s(r.get("状態"))
        method  = _s(r.get("支払い方法")) or "不明"
        customer = _s(r.get("顧客名(HN)")) or "不明"

        match_idx, store, usage = None, "", (paid_at.normalize() if pd.notna(paid_at) else pd.NaT)
        if not yk.empty and inq:
            hit = yk[yk["予約ID"].astype(str) == inq]
            if not hit.empty:
                match_idx = hit.index[0]
                store = _s(hit.iloc[0].get("店舗"))
                if pd.notna(hit.iloc[0].get("利用日")):
                    usage = hit.iloc[0]["利用日"]
                # 顧客分析で同じ人として数えるため、予約側の顧客名に揃える
                customer = _s(hit.iloc[0].get("顧客名")) or customer
        # 支払いリンクCSVのHNは「(名前)」と括弧で囲まれていることがある
        m_paren = re.fullmatch(r"[(（](.*)[)）]", customer)
        if match_idx is None and m_paren:
            customer = m_paren.group(1).strip() or customer

        if "支払い済み" not in status:
            action = "支払い済みでないためスキップ"
        elif not yk.empty and (yk["予約ID"].astype(str) == YOYAKURU_LINK_PREFIX + pay_id).any():
            action = "計上済みのためスキップ"
        elif match_idx is not None:
            m = md.loc[match_idx]
            confirmed = bool(m.get("確認済み")) and not (m.get("入金ステータス") == BAD_DEBT_STATUS)
            m_actual = float(m.get("実売上") or 0)
            if not confirmed or m_actual == 0:
                action = "予約を入金済みに更新"
            elif abs(m_actual - actual) < 1:
                action = "計上済みのためスキップ"
            else:
                action = "新規追加"      # 予約とは別の追加支払い（金額が違う）
        else:
            action = "新規追加"

        rows.append({
            "処理": action, "支払いID": pay_id, "問い合わせ番号": inq, "顧客名": customer,
            "理由": _s(r.get("理由")), "店舗": store, "利用日": usage, "支払日": paid_at,
            "支払い方法": method, "売上": amount, "返金": refund, "実売上": actual, "手取り": net,
            "_match": match_idx,
        })
    return pd.DataFrame(rows)


def apply_yoyakuru_link(prep: pd.DataFrame) -> Tuple[int, int]:
    """prepare_yoyakuru_link の結果を master_data に反映。（追加件数, 更新件数）を返す"""
    md = st.session_state.master_data.copy()
    added, updated = [], 0
    for _, r in prep.iterrows():
        method = f"支払いリンク（{r['支払い方法']}）"
        fee    = max(float(r["実売上"]) - float(r["手取り"]), 0.0)
        rate   = round(fee / r["実売上"] * 100, 1) if r["実売上"] else 0.0
        if r["処理"] == "予約を入金済みに更新":
            i = r["_match"]
            for col, val in {"決済方法": method, "売上": float(r["売上"]), "割引": 0.0,
                             "返金": float(r["返金"]), "実売上": float(r["実売上"]),
                             "手数料率": rate, "手数料": fee, "手取り": float(r["手取り"]),
                             "支払日": r["支払日"], "確認済み": True, "入金額": float(r["実売上"]),
                             "入金ステータス": "入金済み", "未入金確定日": pd.NaT}.items():
                md.at[i, col] = val
            updated += 1
        elif r["処理"] == "新規追加":
            usage = pd.Timestamp(r["利用日"]) if pd.notna(r["利用日"]) else pd.NaT
            added.append({
                "利用日": usage, "支払日": r["支払日"],
                "月": usage.strftime("%Y-%m") if pd.notna(usage) else None,
                "店舗": r["店舗"], "顧客名": r["顧客名"],
                "予約ID": YOYAKURU_LINK_PREFIX + r["支払いID"], "決済方法": method,
                "売上": float(r["売上"]), "割引": 0.0, "返金": float(r["返金"]),
                "実売上": float(r["実売上"]), "手数料率": rate, "手数料": fee,
                "手取り": float(r["手取り"]), "プラットフォーム": "よやクル",
                "データ種別": "CSV", "確認済み": True,
            })
    if added:
        md = pd.concat([md, pd.DataFrame(added)], ignore_index=True)
    st.session_state.master_data = md.reset_index(drop=True)
    return len(added), updated


def render_yoyakuru_link_import(df_raw: pd.DataFrame, file_key: str):
    """データ取込画面：よやクル支払いリンクCSVの確認・取込"""
    st.success("✅ **よやクル（支払いリンク）** と判別")
    st.caption("「問い合わせ番号」で取込済みのよやクル予約と突き合わせ、店舗・利用日を引き継ぎます。"
               "先によやクルの決済CSVを取込んでおくと、自動で店舗が入ります。")
    prep = prepare_yoyakuru_link(df_raw)
    if prep.empty:
        st.warning("取込める行がありません。")
        return

    stores = list(st.session_state.stores)
    need_store = (prep["処理"] == "新規追加") & (prep["店舗"] == "")
    if need_store.any():
        st.warning(f"⚠️ {int(need_store.sum())} 件は予約が見つからず店舗が分かりません。下の表で「店舗」を選んでください。")
    show_cols = ["処理", "店舗", "利用日", "顧客名", "理由", "実売上", "支払い方法", "支払日", "問い合わせ番号"]
    edited = st.data_editor(
        prep[show_cols], hide_index=True, use_container_width=True, key=f"plink_{file_key}",
        disabled=[c for c in show_cols if c not in ("店舗", "利用日")],
        column_config={
            "店舗":   st.column_config.SelectboxColumn("店舗", options=stores),
            "利用日": st.column_config.DateColumn("利用日"),
            "実売上": st.column_config.NumberColumn("金額", format="¥%d"),
        },
    )
    prep["店舗"] = edited["店舗"].fillna("").values
    prep["利用日"] = pd.to_datetime(edited["利用日"], errors="coerce").values

    todo = prep[prep["処理"].isin(["新規追加", "予約を入金済みに更新"])]
    st.caption("　".join(f"{k}: {v} 件" for k, v in prep["処理"].value_counts().items()))
    missing = (todo["処理"] == "新規追加") & (todo["店舗"] == "")
    if todo.empty:
        st.info("新しく反映するものはありません。")
    elif missing.any():
        st.button("✅ よやクルに反映する", key=f"plink_btn_{file_key}", disabled=True,
                  help="店舗が空の行があります")
    elif st.button(f"✅ よやクルに反映する（{len(todo)} 件 / {fmt_yen(todo['実売上'].sum())}）",
                   key=f"plink_btn_{file_key}"):
        n_add, n_upd = apply_yoyakuru_link(prep)
        st.session_state._import_msg = (f"{file_key}: よやクル支払いリンク "
                                        f"{n_add:,} 件を追加・{n_upd:,} 件の予約を入金済みに更新")
        save_state()
        _rebuild_cache()
        st.rerun()


MANUAL_COLS = ["利用日", "店舗", "顧客名", "売上", "手取り（振込額）", "決済方法"]

_YMD_RE = re.compile(r"(\d{4})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})")
_MD_RE  = re.compile(r"^\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})")


def parse_manual_dates(series: pd.Series) -> pd.Series:
    """手入力・貼り付けの日付をできるだけ拾う。
    「2026/8/1」「2026-08-02」「2026年8月1日」「8/1（年なし→今年）」「2026/8/1 10:00〜」に対応。"""
    parsed = pd.to_datetime(series, errors="coerce")
    for i in series.index:
        if pd.notna(parsed[i]):
            continue
        raw = unicodedata.normalize("NFKC", str(series[i])).strip()
        if not raw or raw.lower() in ("nan", "none", "nat"):
            continue
        m = _YMD_RE.search(raw)
        if m:
            y, mo, d = (int(g) for g in m.groups())
        else:
            m = _MD_RE.match(raw)
            if not m:
                continue
            mo, d = (int(g) for g in m.groups())
            y = datetime.now().year   # 年が無い場合は今年とみなす
        try:
            parsed[i] = pd.Timestamp(year=y, month=mo, day=d)
        except ValueError:
            continue
    return pd.to_datetime(parsed, errors="coerce")


def register_manual_rows(platform: str, rows: pd.DataFrame) -> Tuple[int, int, list]:
    """手入力／貼り付けの行を master_data に登録する。
    戻り値: (新規件数, 重複スキップ件数, 取り込めなかった行の説明)"""
    df = rows.copy()
    for c in MANUAL_COLS:
        if c not in df.columns:
            df[c] = None

    利用日     = parse_manual_dates(df["利用日"])
    売上       = parse_amount(df["売上"].astype(str))
    手取り入力 = parse_amount(df["手取り（振込額）"].astype(str))

    skipped = []
    for i in df.index:
        if pd.isna(利用日[i]) and pd.isna(売上[i]):
            continue   # 空行は黙って無視
        if pd.isna(利用日[i]):
            skipped.append(f"{i + 1}行目: 利用日が読めません（{df.at[i, '利用日']}）")
        elif pd.isna(売上[i]):
            skipped.append(f"{i + 1}行目: 売上が読めません（{df.at[i, '売上']}）")

    ok = 利用日.notna() & 売上.notna()
    if not ok.any():
        return 0, 0, skipped

    df, 利用日, 売上, 手取り入力 = df[ok], 利用日[ok], 売上[ok], 手取り入力[ok]

    店舗   = df["店舗"].astype(str).apply(lambda n: apply_store_mapping(platform, n))
    顧客名 = df["顧客名"].fillna("").astype(str).replace("", "不明")
    決済方法 = df["決済方法"].fillna("").astype(str).replace("", "不明")

    fee_rate = float(st.session_state.platform_fees.get(
        platform, DEFAULT_PLATFORM_FEES.get(platform, 30.0)))
    手数料率 = pd.Series(fee_rate, index=df.index, dtype=float)
    手取り   = 売上 * (1 - fee_rate / 100)
    # 振込額を直接入力した行は、その実額から手数料を逆算する
    直接 = 手取り入力.notna() & (手取り入力 > 0)
    手取り.loc[直接]   = 手取り入力[直接]
    手数料率.loc[直接] = ((売上[直接] - 手取り入力[直接]) / 売上[直接].replace(0, pd.NA) * 100).fillna(0).round(1)
    手数料 = 売上 - 手取り

    # 同じ内容の行が同一バッチ内に複数あっても消えないよう連番を付ける
    ids, seen = [], {}
    for d, s, c, a in zip(利用日, 店舗, 顧客名, 売上):
        base = f"手入力-{platform}-{d:%Y%m%d}-{s}-{c}-{a:.0f}"
        seen[base] = seen.get(base, 0) + 1
        ids.append(base if seen[base] == 1 else f"{base}-{seen[base]}")

    dp = pd.DataFrame({
        "利用日":         利用日.values,
        "支払日":         利用日.values,
        "月":             pd.Series(利用日.values).dt.strftime("%Y-%m").values,
        "店舗":           店舗.values,
        "顧客名":         顧客名.values,
        "予約ID":         ids,
        "決済方法":       決済方法.values,
        "売上":           売上.values,
        "割引":           0.0,
        "返金":           0.0,
        "実売上":         売上.values,
        "手数料率":       手数料率.values,
        "手数料":         手数料.values,
        "手取り":         手取り.values,
        "プラットフォーム": platform,
        "データ種別":     "手入力",
        "確認済み":       True,
    })

    existing = st.session_state.master_data
    if existing.empty:
        merged = dp
    else:
        merged = pd.concat([existing, dp], ignore_index=True)
        merged = merged.drop_duplicates(subset=["プラットフォーム", "予約ID"], keep="first")
    new_count = len(merged) - len(existing)
    st.session_state.master_data = merged.reset_index(drop=True)
    return new_count, len(dp) - new_count, skipped


def parse_pasted_table(text: str, has_header: bool) -> Optional[pd.DataFrame]:
    """管理画面からコピーした表（タブ区切り／カンマ区切り）をDataFrameにする"""
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        return None
    sep  = "\t" if any("\t" in l for l in lines) else ","
    rows = [l.split(sep) for l in lines]
    width = max(len(r) for r in rows)
    rows = [[c.strip() for c in r] + [""] * (width - len(r)) for r in rows]
    if has_header and len(rows) > 1:
        header = [c if c else f"列{i+1}" for i, c in enumerate(rows[0])]
        return pd.DataFrame(rows[1:], columns=header)
    return pd.DataFrame(rows, columns=[f"列{i+1}" for i in range(width)])


NONE_LABEL = "（なし）"

# 列名の自動推測用キーワード（前方から優先）
COLUMN_HINTS = {
    "usage_date":     ["利用日時", "利用日", "利用開始", "実施日", "ご利用日", "予約日", "開始日"],
    "date":           ["決済日", "支払日", "お支払日", "入金日", "振込", "売上日", "成約日"],
    "store":          ["スペース名", "施設名", "店舗名", "店舗", "物件", "会場",
                       "ルーム", "部屋", "スペース", "施設"],
    "amount":         ["利用料", "料金", "利用金額", "予約金額", "成約金額", "売上金額", "合計金額", "決済元金", "金額"],
    "net_amount":     ["オーナー収益", "振込予定", "振込金額", "手取り", "受取", "支払金額", "入金額"],
    "refund":         ["返金", "キャンセル料"],
    "discount":       ["割引", "クーポン", "値引"],
    "booking_id":     ["予約ID", "予約番号", "決済ID", "受付番号", "注文番号", "ID"],
    "customer":       ["予約者名", "ゲスト名", "利用者名", "お名前", "顧客名", "氏名", "HN",
                       "会員名", "利用者", "名前"],
    "payment_method": ["決済方法", "支払方法", "お支払い方法", "支払い方法"],
}


MONEY_FIELDS = {"amount", "net_amount", "refund", "discount"}


def _guess_col(cols: list, field: str) -> str:
    """列名からそれらしい列を推測（見つからなければ「（なし）」）"""
    for kw in COLUMN_HINTS.get(field, []):
        for c in cols:
            # 「振込予定日」のような日付の列を、金額の欄に当てないようにする
            if field in MONEY_FIELDS and str(c).endswith(("日", "日時")):
                continue
            if kw in str(c):
                return c
    return NONE_LABEL


def render_schema_builder(df_raw: pd.DataFrame, key_suffix: str = ""):
    """未登録のCSV形式（よやっぴん・カシカシ等）に列を割り当てて登録するフォーム。
    登録内容は config.json の csv_formats に保存され、以降は自動判別される。"""
    cols    = df_raw.columns.tolist()
    options = [NONE_LABEL] + cols
    NEW     = "＋ 新しい媒体名を入力"

    with st.form(f"schema_form_{key_suffix}"):
        st.markdown("##### 1️⃣ 媒体を選ぶ")
        c1, c2 = st.columns(2)
        with c1:
            cand = [p for p in all_platforms() if p not in PLATFORM_SCHEMAS]
            plat_choice = st.selectbox("媒体（プラットフォーム）", cand + [NEW],
                                       key=f"sb_plat_{key_suffix}")
        with c2:
            plat_new = st.text_input("新しい媒体名（上で「新しい媒体名」を選んだ場合）",
                                     key=f"sb_platnew_{key_suffix}", placeholder="例: カシカシ")

        st.markdown("##### 2️⃣ 列を割り当てる")
        st.caption("必須は「利用日」「店舗名」「売上金額」。手取り列があれば実際の手数料が自動計算されます。")
        sel = {}
        fcols = st.columns(2)
        for i, (field, label, required) in enumerate(SCHEMA_FIELDS):
            guess = _guess_col(cols, field)
            with fcols[i % 2]:
                sel[field] = st.selectbox(
                    f"{label}{' *' if required else ''}",
                    options,
                    index=options.index(guess) if guess in options else 0,
                    key=f"sb_{field}_{key_suffix}",
                )

        st.markdown("##### 3️⃣ オプション")
        c3, c4 = st.columns(2)
        with c3:
            mmdd = st.checkbox("利用日に年が無い（例「08/15 (金) 10:00〜」）",
                               key=f"sb_mmdd_{key_suffix}")
        with c4:
            bank_kw = st.text_input("手動入金確認が必要な決済方法（カンマ区切り）",
                                    key=f"sb_bank_{key_suffix}",
                                    placeholder="例: 銀行振込, オフライン決済")

        submitted = st.form_submit_button("💾 この形式を登録する")

    if not submitted:
        return

    platform = plat_new.strip() if plat_choice == NEW else plat_choice
    if not platform:
        st.error("媒体名を入力してください。")
        return
    if platform in PLATFORM_SCHEMAS:
        st.error(f"「{platform}」は組込み形式のため、ここでは登録できません。")
        return

    picked = {f: (None if v == NONE_LABEL else v) for f, v in sel.items()}
    missing = [label for f, label, req in SCHEMA_FIELDS if req and not picked.get(f)]
    if missing:
        st.error("必須項目が未選択です： " + "、".join(missing))
        return

    # 自動判別用のシグネチャ（この形式を特定できる列の組み合わせ）
    signature = [c for c in [picked.get("amount"), picked.get("store"),
                             picked.get("booking_id") or picked.get("usage_date")] if c]
    schema = {
        "signature":      signature,
        "date":           picked.get("date"),
        "usage_date":     picked.get("usage_date"),
        "store":          picked.get("store"),
        "amount":         picked.get("amount"),
        "refund":         picked.get("refund"),
        "discount":       picked.get("discount"),
        "booking_id":     picked.get("booking_id"),
        "customer":       picked.get("customer"),
        "net_amount":     picked.get("net_amount"),
        "payment_method": picked.get("payment_method"),
        "bank_transfer_keywords": [k.strip() for k in bank_kw.split(",") if k.strip()],
        "usage_date_mmdd": bool(mmdd),
    }

    formats = dict(custom_schemas())
    formats[platform] = schema
    st.session_state.csv_formats = formats
    st.session_state.platform_fees.setdefault(
        platform, DEFAULT_PLATFORM_FEES.get(platform, 30.0))
    save_state()
    st.success(f"✅ 「{platform}」のCSV形式を登録しました。取込ボタンが表示されます。")
    st.rerun()


# ─── サイドバー ───────────────────────────────────────────────────────────────
with st.sidebar:
    st.title(f"🏢 {st.session_state.get('_tenant_name') or '売上管理'}")
    nav = ["📊 ダッシュボード", "🏪 媒体別売上", "📥 データ取込", "📄 請求書管理", "💳 カード経費",
           "🚫 未入金確定", "⚙️ 設定", "📈 損益レポート", "📆 稼働率", "👥 顧客分析", "🔍 予約検索"]
    if is_admin():
        nav.append("🛠 利用者管理")
    page = st.radio("ナビゲーション", nav, label_visibility="collapsed")
    st.divider()
    if "_total_records" not in st.session_state:
        _rebuild_cache()
    total_records = st.session_state._total_records
    pending       = st.session_state._pending_count
    st.caption(f"登録店舗: {len(st.session_state.stores)} 店舗")
    st.caption(f"総レコード: {total_records:,} 件")
    if pending > 0:
        st.warning(f"入金確認待ち: {pending} 件")
    bad_cnt = st.session_state.get("_bad_debt_count", 0)
    if bad_cnt > 0:
        st.error(f"未入金確定: {bad_cnt} 件 / {fmt_yen(st.session_state.get('_bad_debt_amount', 0))}")
    if st.session_state.get("_storage_mode"):
        st.caption(f"💾 {st.session_state._storage_mode}")
    if auth_enabled():
        st.caption(f"👤 {_current_email()}")
        if st.button("ログアウト", key="logout_btn"):
            st.logout()


# ════════════════════════════════════════════════════════════════════════════
# 📊 ダッシュボード
# ════════════════════════════════════════════════════════════════════════════
if page == "📊 ダッシュボード":
    st.title("📊 ダッシュボード")

    df = get_confirmed_data()

    if df is None:
        if not st.session_state.stores:
            st.info("👋 はじめに「⚙️ 設定」→「🏢 店舗管理」で店舗名を登録してください。"
                    "そのあと「📥 データ取込」から各予約サイトのCSVを取り込むと、売上が表示されます。")
        st.info("確認済みデータがありません。「データ取込」からCSVをアップロードしてください。")
        st.subheader("📌 完成イメージ（サンプル）")
        import numpy as np
        rng = np.random.default_rng(42)
        months = pd.date_range("2024-01", periods=6, freq="ME")
        sample_rows = []
        for m in months:
            for store in (st.session_state.stores or ["店舗A", "店舗B"]):
                for plat in PLATFORMS:
                    sample_rows.append({"月": m.strftime("%Y-%m"), "店舗": store,
                                        "プラットフォーム": plat,
                                        "売上": int(rng.integers(50_000, 300_000))})
        df_s = pd.DataFrame(sample_rows)
        c1, c2 = st.columns(2)
        with c1:
            fig = px.bar(df_s.groupby(["月", "店舗"])["売上"].sum().reset_index(),
                         x="月", y="売上", color="店舗", title="月別・店舗別売上（サンプル）")
            st.plotly_chart(fig, use_container_width=True)
        with c2:
            fig2 = px.pie(df_s.groupby("プラットフォーム")["売上"].sum().reset_index(),
                          values="売上", names="プラットフォーム", title="プラットフォーム別売上（サンプル）")
            st.plotly_chart(fig2, use_container_width=True)
        st.stop()

    # ── 期間を選択 ──
    months_all = sorted([m for m in df["月"].dropna().unique().tolist() if m])
    if not months_all:
        st.warning("月が入っているデータがありません。")
        st.stop()

    this_month = datetime.now().strftime("%Y-%m")
    this_year  = datetime.now().strftime("%Y")

    st.subheader("📅 期間を選択")
    preset = st.radio(
        "期間",
        ["全期間", "今月", "先月", "直近3ヶ月", "直近6ヶ月", "今年", "カスタム"],
        index=0, horizontal=True, key="dash_period", label_visibility="collapsed",
    )

    def _last_n(n: int):
        past = [m for m in months_all if m <= this_month]
        base = past if past else months_all
        return base[-n:][0], base[-1]

    if preset == "全期間":
        m_start, m_end = months_all[0], months_all[-1]
    elif preset == "今月":
        m_start = m_end = this_month
    elif preset == "先月":
        prev = (pd.Timestamp(this_month + "-01") - pd.DateOffset(months=1)).strftime("%Y-%m")
        m_start = m_end = prev
    elif preset == "直近3ヶ月":
        m_start, m_end = _last_n(3)
    elif preset == "直近6ヶ月":
        m_start, m_end = _last_n(6)
    elif preset == "今年":
        in_year = [m for m in months_all if m.startswith(this_year)]
        m_start, m_end = (in_year[0], in_year[-1]) if in_year else (this_month, this_month)
    else:  # カスタム
        m_start, m_end = st.select_slider(
            "対象月の範囲", options=months_all,
            value=(months_all[0], months_all[-1]), key="dash_custom_range",
        )

    dfp = df[(df["月"] >= m_start) & (df["月"] <= m_end)].copy()
    st.caption(f"対象期間: **{m_start} 〜 {m_end}**　（{len(dfp):,} 件）")

    if dfp.empty:
        st.warning("この期間に該当するデータがありません。別の期間を選んでください。")
        st.stop()

    # ── 期間の売上サマリー ──
    st.divider()
    st.subheader(f"💰 {m_start} 〜 {m_end} の売上")
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("総売上",     fmt_yen(dfp["売上"].sum()))
    c2.metric("実売上",     fmt_yen(dfp["実売上"].sum()) if "実売上" in dfp.columns else "-")
    c3.metric("手数料合計", fmt_yen(dfp["手数料"].sum()))
    c4.metric("手取り合計", fmt_yen(dfp["手取り"].sum()))
    c5.metric("予約件数",   f"{len(dfp):,} 件")

    _bad_dash = get_bad_debt_data()
    if _bad_dash is not None:
        _bad_p = _bad_dash[(_bad_dash["月"] >= m_start) & (_bad_dash["月"] <= m_end)]
        if not _bad_p.empty:
            st.caption(f"🚫 この期間の未入金確定（売上に含みません）: "
                       f"{len(_bad_p)} 件 / {fmt_yen(_bad_p['実売上'].sum())}")

    # ── それぞれの売上（内訳）──
    def breakdown(key: str) -> pd.DataFrame:
        agg_cols = {"売上": ("売上", "sum"), "手数料": ("手数料", "sum"),
                    "手取り": ("手取り", "sum"), "件数": ("売上", "count")}
        if "実売上" in dfp.columns:
            agg_cols["実売上"] = ("実売上", "sum")
        out = dfp.groupby(key).agg(**agg_cols).reset_index()
        total_sales = out["売上"].sum()
        out["構成比"] = (out["売上"] / total_sales * 100).round(1) if total_sales else 0.0
        cols = [key, "売上"] + (["実売上"] if "実売上" in out.columns else []) + \
               ["手数料", "手取り", "件数", "構成比"]
        return out[cols].sort_values("売上", ascending=False)

    def show_breakdown(bk: pd.DataFrame):
        money = {c: fmt_yen for c in ["売上", "実売上", "手数料", "手取り"] if c in bk.columns}
        st.dataframe(bk.style.format({**money, "構成比": "{:.1f}%"}),
                     hide_index=True, use_container_width=True)

    st.divider()
    st.subheader("📋 内訳（この期間のそれぞれの売上）")
    bd_tabs = ["🏪 店舗別", "📱 媒体別", "🏪×📱 店舗×媒体", "📅 月別"]
    if "決済方法" in dfp.columns:
        bd_tabs.append("💳 決済方法別")
    tabs = st.tabs(bd_tabs)

    with tabs[0]:
        bk_store = breakdown("店舗")
        show_breakdown(bk_store)
        st.plotly_chart(px.bar(bk_store, x="店舗", y="売上", title=f"店舗別売上（{m_start}〜{m_end}）"),
                        use_container_width=True)
    with tabs[1]:
        bk_plat = breakdown("プラットフォーム")
        show_breakdown(bk_plat)
        st.plotly_chart(px.pie(bk_plat, values="売上", names="プラットフォーム",
                               title=f"媒体別売上（{m_start}〜{m_end}）"),
                        use_container_width=True)
    with tabs[2]:
        cross = dfp.pivot_table(index="店舗", columns="プラットフォーム", values="売上",
                                aggfunc="sum", fill_value=0, margins=True, margins_name="合計")
        st.dataframe(cross.style.format(fmt_yen), use_container_width=True)
    with tabs[3]:
        bk_month = breakdown("月").sort_values("月")
        show_breakdown(bk_month)
        st.plotly_chart(px.bar(dfp.groupby(["月", "店舗"])["売上"].sum().reset_index(),
                               x="月", y="売上", color="店舗",
                               title="月別・店舗別売上", barmode="group"),
                        use_container_width=True)
        st.plotly_chart(px.bar(dfp.groupby(["月", "プラットフォーム"])["売上"].sum().reset_index(),
                               x="月", y="売上", color="プラットフォーム",
                               title="月別・媒体別売上"),
                        use_container_width=True)
    if "決済方法" in dfp.columns:
        with tabs[4]:
            bk_pay = breakdown("決済方法")
            show_breakdown(bk_pay)
            st.plotly_chart(px.pie(bk_pay, values="売上", names="決済方法",
                                   title=f"決済方法別売上（{m_start}〜{m_end}）"),
                            use_container_width=True)

    # ── 期間データの書き出し ──
    st.divider()
    with st.expander("📤 この期間の集計をダウンロード", expanded=False):
        pbuf = io.BytesIO()
        with pd.ExcelWriter(pbuf, engine="openpyxl") as writer:
            breakdown("月").sort_values("月").to_excel(writer, sheet_name="月別", index=False)
            breakdown("店舗").to_excel(writer, sheet_name="店舗別", index=False)
            breakdown("プラットフォーム").to_excel(writer, sheet_name="媒体別", index=False)
            if "決済方法" in dfp.columns:
                breakdown("決済方法").to_excel(writer, sheet_name="決済方法別", index=False)
            dfp.to_excel(writer, sheet_name="明細", index=False)
        st.download_button(
            "📊 Excelをダウンロード", data=pbuf.getvalue(),
            file_name=f"売上_{m_start}_{m_end}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ════════════════════════════════════════════════════════════════════════════
# 🏪 媒体別売上（店舗 × プラットフォーム × 月）
# ════════════════════════════════════════════════════════════════════════════
elif page == "🏪 媒体別売上":
    st.title("🏪 媒体別売上")
    st.caption("よやクル・インスタベース・スペースマーケット・よやっぴん・カシカシなど、"
               "媒体ごとの売上を店舗別・月別に表示します。")

    df = get_confirmed_data()
    if df is None:
        st.info("確認済みデータがありません。「データ取込」からCSVをアップロードしてください。")
        st.stop()

    metric_label = st.radio(
        "表示する金額",
        ["売上", "実売上", "手取り"],
        horizontal=True,
        help="売上=額面　実売上=返金・割引差引後　手取り=手数料差引後",
    )

    # データに存在するプラットフォーム（主要3媒体を先頭に、請求書等は後ろに）
    present    = list(df["プラットフォーム"].unique())
    plat_order = [p for p in PLATFORMS if p in present] + [p for p in present if p not in PLATFORMS]

    # 表示する店舗 = 設定の店舗 ∪ データに実在する店舗（設定漏れの店舗も取りこぼさない）
    data_stores  = [s for s in df["店舗"].dropna().astype(str).unique() if s.strip()]
    store_list   = list(st.session_state.stores) + [s for s in data_stores if s not in st.session_state.stores]
    unconfigured = [s for s in data_stores if s not in st.session_state.stores]
    if unconfigured:
        st.caption("⚠️ 設定の店舗一覧に未登録ですが、データに売上がある店舗も表示しています："
                   + "、".join(unconfigured))

    # 日付が読めず「月」が空の行は月別の表に出ないので、件数を知らせる
    _no_month = _no_month_mask(df)
    if _no_month.any():
        _nm = df[_no_month].groupby("プラットフォーム")[metric_label].agg(["count", "sum"])
        st.warning("⚠️ 利用日が読めず月別の表に入っていないデータがあります（上部の合計には含まれます）："
                   + "、".join(f"{p} {int(r['count'])}件 {fmt_yen(r['sum'])}" for p, r in _nm.iterrows())
                   + "　→「データ取込」でその媒体のCSVを取込み直すと、この行は削除され正しい月で登録されます。")
        with st.expander("月が空のデータを確認・削除する"):
            st.dataframe(df[_no_month], use_container_width=True)
            if st.button("🗑️ 月が空のデータを削除する", key="del_no_month"):
                for _k in ("master_data", "invoice_data"):
                    _d = st.session_state[_k]
                    if not _d.empty and "月" in _d.columns:
                        st.session_state[_k] = _d[~_no_month_mask(_d)].reset_index(drop=True)
                save_state()
                _rebuild_cache()
                st.rerun()

    def pivot_store_platform(d: pd.DataFrame) -> pd.DataFrame:
        """月（行）× プラットフォーム（列）の売上クロス集計。合計行・列付き。"""
        pv = (
            d.pivot_table(index="月", columns="プラットフォーム",
                          values=metric_label, aggfunc="sum", fill_value=0)
             .reindex(columns=plat_order, fill_value=0)
             .sort_index()
        )
        pv["合計"] = pv.sum(axis=1)
        total_row = pd.DataFrame(pv.sum(axis=0)).T
        total_row.index = ["合計"]
        return pd.concat([pv, total_row])

    fmt_map = {c: fmt_yen for c in plat_order + ["合計"]}

    def show_store(d: pd.DataFrame, title: str):
        cols = st.columns(len(plat_order) + 1)
        for j, p in enumerate(plat_order):
            cols[j].metric(p, fmt_yen(d[d["プラットフォーム"] == p][metric_label].sum()))
        cols[-1].metric("合計", fmt_yen(d[metric_label].sum()))

        st.dataframe(pivot_store_platform(d).style.format(fmt_map), use_container_width=True)

        g = d.groupby(["月", "プラットフォーム"])[metric_label].sum().reset_index()
        fig = px.bar(g, x="月", y=metric_label, color="プラットフォーム",
                     title=title, category_orders={"プラットフォーム": plat_order})
        st.plotly_chart(fig, use_container_width=True)

    tab_all, *tab_stores = st.tabs(["🌐 事業全体"] + store_list)

    with tab_all:
        st.subheader("事業全体（全店舗合算）")
        show_store(df, f"月別・媒体別 {metric_label}（全店舗）")

    for i, store in enumerate(store_list):
        with tab_stores[i]:
            sd = df[df["店舗"] == store]
            if sd.empty:
                st.info(f"{store} のデータはまだありません。")
                continue
            st.subheader(store)
            show_store(sd, f"{store}：月別・媒体別 {metric_label}")

    # ── 店舗 × 媒体 × 月 のクロス集計をCSVダウンロード ──
    st.divider()
    cross = (
        df.pivot_table(index=["店舗", "月"], columns="プラットフォーム",
                       values=metric_label, aggfunc="sum", fill_value=0)
          .reindex(columns=plat_order, fill_value=0)
    )
    cross["合計"] = cross.sum(axis=1)
    csv = cross.reset_index().to_csv(index=False).encode("utf-8-sig")
    st.download_button(
        "📥 店舗×媒体×月 CSVをダウンロード", data=csv,
        file_name=f"store_platform_{metric_label}_{datetime.now().strftime('%Y%m%d')}.csv",
        mime="text/csv",
    )


# ════════════════════════════════════════════════════════════════════════════
# 📥 データ取込
# ════════════════════════════════════════════════════════════════════════════
elif page == "📥 データ取込":
    st.title("📥 データ取込")
    st.caption("CSVをアップロードするとプラットフォームを自動判別します。重複は予約ID/決済IDで自動スキップ。"
               "未対応の媒体（よやっぴん・カシカシ等）は、その場で列を割り当てれば取込＆次回から自動判別されます。")

    if st.session_state.get("_import_msg"):
        st.success("✅ " + st.session_state.pop("_import_msg"))

    # ── CSV アップロード ──
    uploaded_files = st.file_uploader(
        "CSVファイルをアップロード（複数可）",
        type=["csv"],
        accept_multiple_files=True,
        key="csv_uploader",
    )

    if uploaded_files:
        for uploaded in uploaded_files:
            st.divider()
            st.subheader(f"📄 {uploaded.name}")

            df_raw = None
            for enc in ["utf-8-sig", "utf-8", "shift-jis", "cp932"]:
                for sep in [",", "\t"]:
                    try:
                        uploaded.seek(0)
                        tmp = pd.read_csv(uploaded, encoding=enc, sep=sep)
                        if len(tmp.columns) > 1:
                            df_raw = tmp
                            break
                    except Exception:
                        continue
                if df_raw is not None:
                    break

            if df_raw is None:
                st.error("読み込み失敗：文字コードを確認してください。")
                continue

            if is_yoyakuru_link_csv(df_raw.columns.tolist()):
                render_yoyakuru_link_import(df_raw, uploaded.name)
                continue

            platform = detect_platform(df_raw.columns.tolist())
            if platform is None:
                st.warning("プラットフォームを自動判別できませんでした。下でCSVの列を割り当てると、この形式を登録できます（次回から自動判別されます）。")
                st.caption("検出された列名:")
                st.code(", ".join(df_raw.columns.tolist()))
                st.dataframe(df_raw.head(3), use_container_width=True)
                render_schema_builder(df_raw, key_suffix=uploaded.name)
                continue

            schema = get_schema(platform)
            c1, c2 = st.columns([1, 2])
            with c1:
                st.success(f"✅ **{platform}** と判別")
                st.caption(f"{len(df_raw):,} 行")
                if schema.get("bank_transfer_keywords"):
                    st.info("⚠️ 銀行振込は取込後に手動確認が必要です")
            with c2:
                fee_rate = st.session_state.platform_fees.get(platform, DEFAULT_PLATFORM_FEES.get(platform, 30.0))
                info = {
                    "利用日":  schema.get("usage_date") or "なし",
                    "店舗名":  schema.get("store"),
                    "売上":    schema.get("amount"),
                    "返金":    schema.get("refund") or "なし",
                    "割引":    schema.get("discount") or "なし",
                    "手取り":  schema.get("net_amount") or (
                        f"手数料率 {fee_rate}% ＋ 1件{PLATFORM_FIXED_FEES[platform]}円 から計算"
                        if PLATFORM_FIXED_FEES.get(platform) else f"手数料率 {fee_rate}% から計算"),
                    "予約ID":  schema.get("booking_id") or "自動生成（利用日＋店舗＋金額）",
                    "顧客名":  schema.get("customer") or "なし",
                    "決済方法": schema.get("payment_method") or "なし",
                }
                st.dataframe(pd.DataFrame(info.items(), columns=["項目", "対応列"]),
                             hide_index=True, use_container_width=True)

            st.dataframe(df_raw.head(3), use_container_width=True)

            if st.button("✅ このCSVを取込む", key=f"import_{uploaded.name}"):
                new_cnt, dup_cnt = process_csv(df_raw, platform)
                removed = st.session_state.get("_last_import_removed", 0)
                msg = f"{uploaded.name}: {platform} {new_cnt:,} 件を登録（重複スキップ: {dup_cnt:,} 件）"
                if removed:
                    msg += f"／日付が読めていなかった旧データ {removed:,} 件を置き換え"
                st.session_state._import_msg = msg
                save_state()
                _rebuild_cache()
                st.rerun()

    # ── ✍️ 手入力（CSV出力が無い媒体用）──
    st.divider()
    st.subheader("✍️ 手入力で売上を登録")
    st.caption("よやっぴんのようにCSV出力が無い媒体は、ここから登録します。"
               "1件ずつ入力するか、管理画面の一覧をコピーして貼り付けてください。")

    mc1, mc2 = st.columns([1, 2])
    with mc1:
        # CSV出力が無い媒体で使うことが多いので、よやっぴんがあれば初期選択にする
        m_options = all_platforms()
        m_default = m_options.index("よやっぴん") if "よやっぴん" in m_options else 0
        m_platform = st.selectbox("媒体", m_options, index=m_default, key="manual_platform")
    with mc2:
        m_rate = st.session_state.platform_fees.get(
            m_platform, DEFAULT_PLATFORM_FEES.get(m_platform, 30.0))
        st.caption(f"手数料率 **{m_rate}%** で手取りを計算します（設定 → 💳 手数料設定 で変更）。"
                   "「手取り（振込額）」を入力した行は、その実額を優先します。")

    tab_edit, tab_paste = st.tabs(["⌨️ 1件ずつ入力", "📋 貼り付けて取込"])

    with tab_edit:
        with st.form("manual_single_form"):
            f1, f2, f3 = st.columns(3)
            with f1:
                f_date  = st.date_input("利用日 *", value=datetime.now().date(), key="manual_date")
                f_store = st.selectbox("店舗 *", st.session_state.stores, key="manual_store")
            with f2:
                f_amount = st.number_input("売上（円）*", min_value=0, step=100, key="manual_amount")
                f_net    = st.number_input("手取り（振込額・円）", min_value=0, step=100,
                                           key="manual_net",
                                           help="0のままなら手数料率から自動計算します")
            with f3:
                f_cust = st.text_input("顧客名", key="manual_cust")
                f_pay  = st.text_input("決済方法", key="manual_pay",
                                       placeholder="例: クレジットカード / 現地払い")
            submitted_manual = st.form_submit_button("✅ この1件を登録")

        if submitted_manual:
            if f_amount <= 0:
                st.error("売上を入力してください。")
            else:
                row = pd.DataFrame([{
                    "利用日": pd.Timestamp(f_date), "店舗": f_store, "顧客名": f_cust,
                    "売上": f_amount, "手取り（振込額）": f_net or None, "決済方法": f_pay,
                }])
                new_cnt, dup_cnt, skipped = register_manual_rows(m_platform, row)
                for s in skipped:
                    st.warning(s)
                if new_cnt > 0:
                    st.success(f"✅ {f_date} / {f_store} / {fmt_yen(f_amount)} を登録しました")
                    save_state()
                    _rebuild_cache()
                    st.rerun()
                elif dup_cnt > 0:
                    st.warning("同じ内容がすでに登録されています（利用日・店舗・顧客名・金額が同一）")

    with tab_paste:
        st.caption("よやっぴんの予約一覧などをドラッグしてコピー → 下に貼り付け（タブ区切り／カンマ区切り）。"
                   "貼り付けたあと、どの列が利用日・店舗・売上かを指定します。")
        pasted    = st.text_area("貼り付け欄", height=150, key="manual_paste",
                                 placeholder="2026/08/01\t元町駅前店\t山田\t3300\n2026/08/02\t加古川駅前店\t佐藤\t5500")
        has_head  = st.checkbox("1行目は見出し行", value=True, key="manual_paste_header")
        df_paste  = parse_pasted_table(pasted, has_head) if pasted.strip() else None

        if df_paste is not None and not df_paste.empty:
            st.dataframe(df_paste.head(5), use_container_width=True)
            opts = [NONE_LABEL] + df_paste.columns.tolist()

            def _pick(label, field, required=False):
                guess = _guess_col(df_paste.columns.tolist(), field)
                return st.selectbox(f"{label}{' *' if required else ''}", opts,
                                    index=opts.index(guess) if guess in opts else 0,
                                    key=f"paste_{field}")

            pc1, pc2, pc3 = st.columns(3)
            with pc1:
                c_date  = _pick("利用日", "usage_date", True)
                c_store = _pick("店舗",   "store", True)
            with pc2:
                c_amt   = _pick("売上",   "amount", True)
                c_net   = _pick("手取り（振込額）", "net_amount")
            with pc3:
                c_cust  = _pick("顧客名", "customer")
                c_pay   = _pick("決済方法", "payment_method")

            fixed_store = None
            if c_store == NONE_LABEL:
                fixed_store = st.selectbox("店舗の列が無い場合はここで指定",
                                           st.session_state.stores, key="paste_fixed_store")

            if st.button("✅ 貼り付けた内容を登録", key="paste_register"):
                if c_date == NONE_LABEL or c_amt == NONE_LABEL:
                    st.error("「利用日」と「売上」の列を指定してください。")
                else:
                    rows = pd.DataFrame({
                        "利用日":          df_paste[c_date],
                        "店舗":            df_paste[c_store] if c_store != NONE_LABEL else fixed_store,
                        "顧客名":          df_paste[c_cust] if c_cust != NONE_LABEL else "",
                        "売上":            df_paste[c_amt],
                        "手取り（振込額）": df_paste[c_net] if c_net != NONE_LABEL else None,
                        "決済方法":        df_paste[c_pay] if c_pay != NONE_LABEL else "",
                    }).reset_index(drop=True)
                    new_cnt, dup_cnt, skipped = register_manual_rows(m_platform, rows)
                    for s in skipped:
                        st.warning(s)
                    if new_cnt > 0:
                        st.success(f"✅ {new_cnt:,} 件を登録しました（重複スキップ: {dup_cnt:,} 件）")
                        save_state()
                        _rebuild_cache()
                        st.rerun()
                    elif dup_cnt > 0:
                        st.warning(f"すべて登録済みでした（{dup_cnt:,} 件）")
                    else:
                        st.info("登録できる行がありませんでした。")

    # 手入力データの確認・削除
    md_manual = st.session_state.master_data
    if not md_manual.empty and "データ種別" in md_manual.columns:
        manual_rows = md_manual[md_manual["データ種別"] == "手入力"]
        if not manual_rows.empty:
            with st.expander(f"📝 手入力で登録済みのデータ（{len(manual_rows)} 件）・修正／削除", expanded=False):
                show = manual_rows[[c for c in ["予約ID", "利用日", "月", "プラットフォーム", "店舗",
                                                "顧客名", "決済方法", "売上", "手数料率", "手取り"]
                                    if c in manual_rows.columns]]
                st.dataframe(show.sort_values("利用日", ascending=False),
                             hide_index=True, use_container_width=True)
                to_delete = st.multiselect("削除する行（予約ID）", manual_rows["予約ID"].tolist(),
                                           key="manual_delete_ids")
                if to_delete and st.button("🗑 選択した手入力データを削除", key="manual_delete_btn"):
                    st.session_state.master_data = md_manual[
                        ~((md_manual["データ種別"] == "手入力") & (md_manual["予約ID"].isin(to_delete)))
                    ].reset_index(drop=True)
                    save_state()
                    _rebuild_cache()
                    st.success(f"{len(to_delete)} 件を削除しました")
                    st.rerun()

    # ── 銀行振込 入金確認 ──
    st.divider()
    st.subheader("🏦 銀行振込 入金確認")

    md = ensure_deposit_cols(st.session_state.master_data)
    st.session_state.master_data = md

    if not md.empty and "確認済み" in md.columns:
        # 未入金確定（貸倒）にしたものは確認待ちから外し、「🚫 未入金確定」ページで管理する
        pending = md[(md["確認済み"] == False) & (md["データ種別"] == "CSV") & (~is_bad_debt(md))]
        if pending.empty:
            st.success("未確認の銀行振込はありません")
        else:
            st.warning(f"入金確認待ち: {len(pending)} 件")

            # ── まとめて未入金確定にする ──
            with st.expander(f"🚫 まとめて未入金確定にする（{len(pending)} 件から選択）", expanded=False):
                st.caption("ずっと入金されない予約を選んで確定します。データは削除されず、"
                           "売上（確認済みデータ）には計上されません。あとから解除もできます。")
                label_map = {bad_debt_label(r): i for i, r in pending.iterrows()}
                picked = st.multiselect("未入金確定にする予約", list(label_map.keys()), key="md_bad_pick")
                bc1, bc2 = st.columns([1, 2])
                with bc1:
                    bad_date = st.date_input("確定日", value=datetime.now().date(), key="md_bad_date")
                with bc2:
                    bad_reason = st.text_input("理由・メモ（任意）", placeholder="例: 連絡つかず／督促3回", key="md_bad_reason")
                if picked and st.button(f"🚫 選択した {len(picked)} 件を未入金確定にする", key="md_bad_btn"):
                    n = set_bad_debt("master_data", [label_map[l] for l in picked], bad_date, bad_reason)
                    save_state()
                    _rebuild_cache()
                    st.success(f"{n} 件を未入金確定にしました")
                    st.rerun()

            for idx, row in pending.iterrows():
                c1, c2 = st.columns([4, 2])
                with c1:
                    st.text(f"予約ID: {row.get('予約ID','')}　顧客: {row.get('顧客名','')}　店舗: {row.get('店舗','')}")
                with c2:
                    st.text(f"{row.get('月','')}　売上: {fmt_yen(row.get('実売上', 0))}")

                with st.expander(f"入金確認・金額編集　予約ID: {row.get('予約ID','')}", expanded=False):
                    ec1, ec2, ec3 = st.columns(3)
                    with ec1:
                        deposit = st.number_input(
                            "実際の入金額（円）", min_value=0, step=100,
                            # 未入力（0）のときは請求額（実売上）を初期値にして、そのまま確認できるように
                            value=_safe_int(row.get("入金額", 0) or row.get("実売上", 0)),
                            key=f"md_dep_{idx}",
                        )
                    with ec2:
                        deposit_status = st.selectbox(
                            "入金ステータス",
                            DEPOSIT_STATUS_OPTIONS,
                            index=0, key=f"md_status_{idx}",
                            help="「未入金確定」は回収不能として確定させる状態です（売上には計上されません）",
                        )
                    with ec3:
                        deposit_date = st.date_input("入金日", value=datetime.now().date(), key=f"md_depdate_{idx}")

                    diff = deposit - row.get("実売上", 0)
                    if diff != 0 and deposit > 0:
                        st.info(f"売上額との差額: {fmt_yen(diff)}")

                    if st.button("✅ 入金確認して保存", key=f"confirm_{idx}"):
                        if deposit_status == BAD_DEBT_STATUS:
                            set_bad_debt("master_data", [idx], deposit_date, "")
                        else:
                            st.session_state.master_data.at[idx, "入金額"] = float(deposit)
                            st.session_state.master_data.at[idx, "入金ステータス"] = deposit_status
                            st.session_state.master_data.at[idx, "支払日"] = pd.Timestamp(deposit_date)
                            st.session_state.master_data.at[idx, "未入金確定日"] = pd.NaT
                            # 入金があった（入金済み／金額不一致）ものは確認済みにして売上へ反映
                            if deposit_status in PAID_STATUSES:
                                st.session_state.master_data.at[idx, "確認済み"] = True
                                st.session_state.master_data.at[idx, "手取り"] = float(deposit)
                            else:
                                st.session_state.master_data.at[idx, "確認済み"] = False
                        save_state()
                        _rebuild_cache()
                        st.rerun()

        # ── 確認済み銀行振込の確認取消・金額修正 ──
        confirmed_bank = md[(md["確認済み"] == True) & (md["データ種別"] == "CSV") & (md["決済方法"].str.contains("銀行", na=False))]
        if not confirmed_bank.empty:
            st.divider()
            st.subheader(f"🟢 入金確認済みの銀行振込 ({len(confirmed_bank)} 件)")
            for idx, row in confirmed_bank.iterrows():
                c1, c2, c3 = st.columns([3, 3, 1])
                with c1:
                    st.text(f"予約ID: {row.get('予約ID','')}　顧客: {row.get('顧客名','')}")
                diff = row.get("入金額", row["実売上"]) - row["実売上"]
                diff_text = f"　差額: {fmt_yen(diff)}" if diff != 0 else ""
                with c2:
                    st.text(f"売上: {fmt_yen(row['実売上'])} → 入金: {fmt_yen(row.get('入金額', row['実売上']))}{diff_text}")
                with c3:
                    if st.button("↩️ 確認取消", key=f"md_unconfirm_{idx}"):
                        st.session_state.master_data.at[idx, "確認済み"] = False
                        st.session_state.master_data.at[idx, "入金ステータス"] = "未入金"
                        st.session_state.master_data.at[idx, "支払日"] = pd.NaT
                        save_state()
                        _rebuild_cache()
                        st.rerun()
    else:
        st.info("CSVデータがまだありません")

    # ── 登録済みデータ一覧 ──
    st.divider()
    st.subheader("📋 登録済みデータ")
    if not md.empty:
        cnt_df = md.groupby(["プラットフォーム", "確認済み"]).size().reset_index(name="件数")
        st.dataframe(cnt_df, hide_index=True, use_container_width=True)
        show_cols = [c for c in ["予約ID", "月", "利用日", "プラットフォーム", "顧客名", "店舗",
                                  "決済方法", "売上", "割引", "返金", "実売上", "手取り", "確認済み"]
                     if c in md.columns]
        st.dataframe(md[show_cols].sort_values("月", ascending=False).head(20),
                     use_container_width=True)
        if st.button("🗑 全CSVデータをクリア"):
            st.session_state.master_data = pd.DataFrame()
            save_state()
            _rebuild_cache()
            st.rerun()
    else:
        st.info("CSVデータが登録されていません")


# ════════════════════════════════════════════════════════════════════════════
# 📄 請求書管理
# ════════════════════════════════════════════════════════════════════════════
elif page == "📄 請求書管理":
    def _customer_key(name) -> str:
        """「井上様」「井上 さん」「School ACTY」「schoolACTY」などを同じ顧客として扱うキー。"""
        return re.sub(r"(様|さま|さん|殿)$", "", _clean_key(name or ""))

    def usual_invoice_store(inv_df: pd.DataFrame, customer, exclude_idx=None) -> Optional[str]:
        """その顧客の過去の請求書で一番多い店舗（2件以上かつ6割以上を占める場合のみ）。"""
        if inv_df is None or inv_df.empty or "顧客名" not in inv_df.columns:
            return None
        key = _customer_key(customer)
        if not key:
            return None
        past = inv_df[inv_df["顧客名"].apply(_customer_key) == key]
        if exclude_idx is not None:
            past = past.drop(index=exclude_idx, errors="ignore")
        counts = past["店舗"].value_counts()
        if counts.empty or counts.iloc[0] < 2 or counts.iloc[0] / counts.sum() < 0.6:
            return None
        return counts.index[0]

    st.title("📄 請求書管理（定期利用・銀行振込）")
    st.caption("定期利用者への請求書を店舗ごとに登録します。手数料なし・入金確認後に売上反映。")

    tab_input, tab_list = st.tabs(["➕ 請求書登録", "📋 請求書一覧・入金確認"])

    with tab_input:
        st.subheader("請求書を登録する")

        c1, c2, c3 = st.columns(3)
        with c1:
            inv_store   = st.selectbox("店舗", st.session_state.stores, index=None,
                                       placeholder="店舗を選択", key="inv_store")
        with c2:
            _cur_month  = datetime.now().strftime("%Y-%m")
            inv_month   = st.selectbox(
                "対象月", MONTH_OPTIONS,
                index=MONTH_OPTIONS.index(_cur_month) if _cur_month in MONTH_OPTIONS else 0,
                key="inv_month",
            )
        with c3:
            inv_number  = st.text_input("請求書番号", placeholder="例: INV-2026-001", key="inv_num")

        c4, c5 = st.columns(2)
        with c4:
            inv_customer = st.text_input("顧客名", key="inv_customer")
        with c5:
            inv_amount   = st.number_input("請求金額（円）", min_value=0, step=100, key="inv_amount")

        _usual = usual_invoice_store(st.session_state.invoice_data, inv_customer)
        if _usual and inv_store and inv_store != _usual:
            st.warning(f"⚠️ 「{inv_customer}」はこれまで **{_usual}** で登録されています。店舗が合っているか確認してください。")
        elif _usual and not inv_store:
            st.info(f"💡 「{inv_customer}」はこれまで **{_usual}** で登録されています。")

        c6, c7 = st.columns(2)
        with c6:
            inv_date     = st.date_input("請求日", key="inv_date")
        with c7:
            inv_note     = st.text_input("備考（任意）", key="inv_note")

        if st.button("📄 請求書を登録", key="add_invoice"):
            if not inv_store or not inv_number or not inv_customer or inv_amount <= 0:
                st.error("店舗・請求書番号・顧客名・金額は必須です")
            else:
                new_row = pd.DataFrame([{
                    "請求書番号":     inv_number,
                    "月":             inv_month,
                    "利用日":         pd.Timestamp(inv_date),
                    "支払日":         pd.NaT,
                    "店舗":           inv_store,
                    "顧客名":         inv_customer,
                    "予約ID":         f"INV-{inv_number}",
                    "決済方法":       "銀行振込（請求書）",
                    "売上":           float(inv_amount),
                    "割引":           0.0,
                    "返金":           0.0,
                    "実売上":         float(inv_amount),
                    "入金額":         0.0,
                    "手数料率":       0.0,
                    "手数料":         0.0,
                    "手取り":         float(inv_amount),
                    "プラットフォーム": "請求書",
                    "データ種別":     "請求書",
                    "確認済み":       False,
                    "入金ステータス": "未入金",
                    "未入金確定日":   pd.NaT,
                    "未入金確定理由": "",
                    "備考":           inv_note,
                }])
                existing_inv = st.session_state.invoice_data
                # 請求書番号で重複チェック
                if not existing_inv.empty and inv_number in existing_inv["請求書番号"].values:
                    st.error(f"請求書番号 {inv_number} は既に登録済みです")
                else:
                    if existing_inv.empty:
                        st.session_state.invoice_data = new_row
                    else:
                        st.session_state.invoice_data = pd.concat(
                            [existing_inv, new_row], ignore_index=True
                        )
                    st.success(f"✅ 請求書 {inv_number} を登録しました（入金確認後に売上反映）")
                    save_state()
                    _rebuild_cache()
                    st.rerun()

    with tab_list:
        inv = ensure_deposit_cols(st.session_state.invoice_data)
        st.session_state.invoice_data = inv

        if inv.empty:
            st.info("請求書データがありません。「請求書登録」タブから追加してください。")
        else:
            # ── 店舗がいつもと違う請求書（登録時の選び間違いの検出）──
            mismatch = []
            for idx, row in inv.iterrows():
                usual = usual_invoice_store(inv, row.get("顧客名"), exclude_idx=idx)
                if usual and row.get("店舗") != usual:
                    mismatch.append((idx, row, usual))
            if mismatch:
                st.warning(f"⚠️ 店舗がいつもと違う請求書が {len(mismatch)} 件あります。"
                           "登録時に店舗を選び間違えていないか確認してください。")
                with st.expander("確認・修正する", expanded=True):
                    if st.button(f"🔧 {len(mismatch)} 件すべて、いつもの店舗に直す", key="inv_fix_all"):
                        for idx, _, usual in mismatch:
                            st.session_state.invoice_data.at[idx, "店舗"] = usual
                        save_state()
                        _rebuild_cache()
                        st.rerun()
                    for idx, row, usual in mismatch:
                        mc1, mc2 = st.columns([4, 2])
                        mc1.write(f"**{row['請求書番号']}**　{row['顧客名']}　月: {row['月']}　{fmt_yen(row['実売上'])}"
                                  f"　店舗: {row['店舗']} → いつもは **{usual}**")
                        if mc2.button(f"{usual} に直す", key=f"inv_fix_{idx}"):
                            st.session_state.invoice_data.at[idx, "店舗"] = usual
                            save_state()
                            _rebuild_cache()
                            st.rerun()

            # ── 未入金一覧（未入金確定にしたものは「🚫 未入金確定」ページで管理）──
            pending_inv = inv[(inv["確認済み"] == False) & (~is_bad_debt(inv))]
            bad_inv     = inv[is_bad_debt(inv)]
            if not bad_inv.empty:
                st.error(f"🚫 未入金確定: {len(bad_inv)} 件 / {fmt_yen(bad_inv['実売上'].sum())}"
                         "（「🚫 未入金確定」ページで一覧・解除できます）")
            if not pending_inv.empty:
                st.subheader(f"🔴 入金未確認 ({len(pending_inv)} 件)")

                # ── まとめて未入金確定にする ──
                with st.expander(f"🚫 まとめて未入金確定にする（{len(pending_inv)} 件から選択）", expanded=False):
                    st.caption("ずっと入金されない請求書を選んで確定します。データは削除されず、"
                               "売上（確認済みデータ）には計上されません。あとから解除もできます。")
                    label_map = {bad_debt_label(r): i for i, r in pending_inv.iterrows()}
                    picked = st.multiselect("未入金確定にする請求書", list(label_map.keys()), key="inv_bad_pick")
                    bc1, bc2 = st.columns([1, 2])
                    with bc1:
                        bad_date = st.date_input("確定日", value=datetime.now().date(), key="inv_bad_date")
                    with bc2:
                        bad_reason = st.text_input("理由・メモ（任意）", placeholder="例: 連絡つかず／督促3回", key="inv_bad_reason")
                    if picked and st.button(f"🚫 選択した {len(picked)} 件を未入金確定にする", key="inv_bad_btn"):
                        n = set_bad_debt("invoice_data", [label_map[l] for l in picked], bad_date, bad_reason)
                        save_state()
                        _rebuild_cache()
                        st.success(f"{n} 件を未入金確定にしました")
                        st.rerun()

                for idx, row in pending_inv.iterrows():
                    c1, c2, c3 = st.columns([3, 2, 2])
                    c1.write(f"**{row['請求書番号']}**　{row['顧客名']}")
                    c2.write(f"店舗: {row['店舗']}　月: {row['月']}")
                    c3.write(f"請求額: {fmt_yen(row['実売上'])}")

                    with st.expander(f"入金確認・編集　{row['請求書番号']}", expanded=False):
                        ec1, ec2 = st.columns(2)
                        with ec1:
                            deposit = st.number_input(
                                "入金額（円）", min_value=0, step=100,
                                # 未入力（0）のときは請求額（実売上）を初期値にして、そのまま確認できるように
                                value=_safe_int(row.get("入金額", 0) or row.get("実売上", 0)),
                                key=f"inv_dep_{idx}",
                            )
                        with ec2:
                            deposit_status = st.selectbox(
                                "入金ステータス",
                                DEPOSIT_STATUS_OPTIONS,
                                index=0, key=f"inv_status_{idx}",
                                help="「未入金確定」は回収不能として確定させる状態です（売上には計上されません）",
                            )
                        deposit_date = st.date_input("入金日", value=datetime.now().date(), key=f"inv_depdate_{idx}")

                        if st.button("✅ 入金確認して保存", key=f"inv_confirm_{idx}"):
                            if deposit_status == BAD_DEBT_STATUS:
                                set_bad_debt("invoice_data", [idx], deposit_date, "")
                            else:
                                st.session_state.invoice_data.at[idx, "入金額"] = float(deposit)
                                st.session_state.invoice_data.at[idx, "入金ステータス"] = deposit_status
                                st.session_state.invoice_data.at[idx, "支払日"] = pd.Timestamp(deposit_date)
                                st.session_state.invoice_data.at[idx, "未入金確定日"] = pd.NaT
                                # 入金があった（入金済み／金額不一致）ものは確認済みにして売上へ反映
                                if deposit_status in PAID_STATUSES:
                                    st.session_state.invoice_data.at[idx, "確認済み"] = True
                                    st.session_state.invoice_data.at[idx, "手取り"] = float(deposit)
                                else:
                                    st.session_state.invoice_data.at[idx, "確認済み"] = False
                            save_state()
                            _rebuild_cache()
                            st.rerun()

            # ── 確認済み一覧 ──
            confirmed_inv = inv[inv["確認済み"] == True]
            if not confirmed_inv.empty:
                st.divider()
                st.subheader(f"🟢 入金確認済み ({len(confirmed_inv)} 件)")
                for idx, row in confirmed_inv.iterrows():
                    c1, c2, c3, c4 = st.columns([3, 2, 2, 2])
                    c1.write(f"**{row['請求書番号']}**　{row['顧客名']}")
                    c2.write(f"店舗: {row['店舗']}　月: {row['月']}")
                    diff = row.get("入金額", row["実売上"]) - row["実売上"]
                    diff_text = f"（差額: {fmt_yen(diff)}）" if diff != 0 else ""
                    c3.write(f"請求: {fmt_yen(row['実売上'])} → 入金: {fmt_yen(row.get('入金額', row['実売上']))}{diff_text}")
                    with c4:
                        if st.button("↩️ 確認取消", key=f"inv_unconfirm_{idx}"):
                            st.session_state.invoice_data.at[idx, "確認済み"] = False
                            st.session_state.invoice_data.at[idx, "入金ステータス"] = "未入金"
                            st.session_state.invoice_data.at[idx, "支払日"] = pd.NaT
                            save_state()
                            _rebuild_cache()
                            st.rerun()

            # ── 請求書の編集 ──
            st.divider()
            st.subheader("✏️ 請求書を編集")
            edit_options = inv["請求書番号"].tolist()
            selected_inv = st.selectbox("編集する請求書を選択", edit_options, key="edit_inv_select")
            if selected_inv:
                edit_idx = inv[inv["請求書番号"] == selected_inv].index[0]
                edit_row = inv.loc[edit_idx]

                with st.form(key=f"edit_form_{edit_idx}"):
                    fc1, fc2, fc3 = st.columns(3)
                    with fc1:
                        new_store = st.selectbox("店舗", st.session_state.stores,
                                                 index=st.session_state.stores.index(edit_row["店舗"]) if edit_row["店舗"] in st.session_state.stores else 0)
                    with fc2:
                        new_month = st.selectbox("対象月", MONTH_OPTIONS,
                                                 index=MONTH_OPTIONS.index(edit_row["月"]) if edit_row["月"] in MONTH_OPTIONS else 0)
                    with fc3:
                        new_customer = st.text_input("顧客名", value=edit_row["顧客名"])

                    fc4, fc5 = st.columns(2)
                    with fc4:
                        new_amount = st.number_input("請求金額（円）", min_value=0, step=100, value=_safe_int(edit_row["実売上"]))
                    with fc5:
                        new_note = st.text_input("備考", value=edit_row.get("備考", "") or "")

                    if st.form_submit_button("💾 変更を保存"):
                        st.session_state.invoice_data.at[edit_idx, "店舗"] = new_store
                        st.session_state.invoice_data.at[edit_idx, "月"] = new_month
                        st.session_state.invoice_data.at[edit_idx, "顧客名"] = new_customer
                        st.session_state.invoice_data.at[edit_idx, "売上"] = float(new_amount)
                        st.session_state.invoice_data.at[edit_idx, "実売上"] = float(new_amount)
                        st.session_state.invoice_data.at[edit_idx, "手取り"] = float(new_amount) if not edit_row["確認済み"] else edit_row.get("入金額", float(new_amount))
                        st.session_state.invoice_data.at[edit_idx, "備考"] = new_note
                        save_state()
                        _rebuild_cache()
                        st.success("✅ 請求書を更新しました")
                        st.rerun()

            # ── 全請求書一覧テーブル ──
            st.divider()
            st.subheader("📋 全請求書一覧")
            show_cols = [c for c in ["請求書番号", "月", "店舗", "顧客名", "実売上", "入金額", "入金ステータス",
                                     "未入金確定日", "確認済み", "備考"]
                         if c in inv.columns]
            fmt_dict = {"実売上": fmt_yen}
            if "入金額" in inv.columns:
                fmt_dict["入金額"] = fmt_yen
            st.dataframe(
                inv[show_cols].style.format(fmt_dict),
                use_container_width=True,
            )

            st.divider()
            if st.button("🗑 全請求書データをクリア"):
                st.session_state.invoice_data = pd.DataFrame()
                save_state()
                _rebuild_cache()
                st.rerun()


# ════════════════════════════════════════════════════════════════════════════
# 🚫 未入金確定
# ════════════════════════════════════════════════════════════════════════════
elif page == "🚫 未入金確定":
    st.title("🚫 未入金確定")
    st.caption("ずっと入金されないまま回収できなかった分をまとめた一覧です。"
               "**売上（ダッシュボード・損益レポート）には計上されません。**"
               "元データは削除せずそのまま残っているので、入金があればいつでも解除できます。")

    BAD_DETAIL_COLS = ["元データ", "請求書番号", "予約ID", "月", "利用日", "店舗", "顧客名",
                       "プラットフォーム", "決済方法", "実売上", "未入金確定日", "未入金確定理由", "備考"]

    tab_bad, tab_add = st.tabs(["🚫 未入金確定 一覧", "➕ 未入金から確定する"])

    # ── 一覧 ──
    with tab_bad:
        bad = get_bad_debt_data()
        if bad is None:
            st.success("未入金確定にしたデータはありません。")
        else:
            c1, c2, c3 = st.columns(3)
            c1.metric("未入金確定 件数", f"{len(bad):,} 件")
            c2.metric("未入金確定 合計額", fmt_yen(bad["実売上"].sum()))
            c3.metric("対象顧客数", f"{bad['顧客名'].fillna('（不明）').nunique():,} 人")

            st.divider()
            sc1, sc2 = st.columns(2)
            by_store = (bad.groupby("店舗")
                           .agg(件数=("実売上", "count"), 未入金確定額=("実売上", "sum"))
                           .reset_index().sort_values("未入金確定額", ascending=False))
            by_month = (bad.groupby("月")
                           .agg(件数=("実売上", "count"), 未入金確定額=("実売上", "sum"))
                           .reset_index().sort_values("月"))
            with sc1:
                st.subheader("🏪 店舗別")
                st.dataframe(by_store.style.format({"未入金確定額": fmt_yen}),
                             hide_index=True, use_container_width=True)
            with sc2:
                st.subheader("📅 月別")
                st.dataframe(by_month.style.format({"未入金確定額": fmt_yen}),
                             hide_index=True, use_container_width=True)
            if not by_month.empty:
                st.plotly_chart(
                    px.bar(by_month, x="月", y="未入金確定額", title="月別 未入金確定額"),
                    use_container_width=True)

            bad_cust = bad.copy()
            bad_cust["顧客名"] = bad_cust["顧客名"].fillna("（不明）").replace("", "（不明）")
            by_customer = (bad_cust.groupby("顧客名")
                                   .agg(件数=("実売上", "count"), 未入金確定額=("実売上", "sum"))
                                   .reset_index().sort_values("未入金確定額", ascending=False))
            st.subheader("👥 顧客別")
            st.dataframe(by_customer.style.format({"未入金確定額": fmt_yen}),
                         hide_index=True, use_container_width=True)

            st.divider()
            st.subheader("📋 明細一覧")
            detail = bad[[c for c in BAD_DETAIL_COLS if c in bad.columns]].copy()
            st.dataframe(detail.style.format({"実売上": fmt_yen}),
                         hide_index=True, use_container_width=True)

            # ── スプレッドシート出力 ──
            st.divider()
            st.subheader("📤 スプレッドシートに出力")
            st.caption("Excel（複数シート）またはCSVでダウンロードできます。"
                       "Googleスプレッドシートには、ダウンロードしたファイルをそのままインポートしてください。")
            dl1, dl2 = st.columns(2)
            xbuf = io.BytesIO()
            with pd.ExcelWriter(xbuf, engine="openpyxl") as writer:
                detail.to_excel(writer,      sheet_name="未入金確定_明細",   index=False)
                by_store.to_excel(writer,    sheet_name="未入金確定_店舗別", index=False)
                by_month.to_excel(writer,    sheet_name="未入金確定_月別",   index=False)
                by_customer.to_excel(writer, sheet_name="未入金確定_顧客別", index=False)
            with dl1:
                st.download_button(
                    "📊 Excelをダウンロード", data=xbuf.getvalue(),
                    file_name=f"未入金確定_{datetime.now().strftime('%Y%m%d')}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True)
            with dl2:
                st.download_button(
                    "📄 CSVをダウンロード",
                    data=detail.to_csv(index=False).encode("utf-8-sig"),
                    file_name=f"未入金確定_{datetime.now().strftime('%Y%m%d')}.csv",
                    mime="text/csv", use_container_width=True)

            # ── 解除 ──
            st.divider()
            st.subheader("↩️ 未入金確定を解除する")
            st.caption("あとから入金があった場合は解除して「未入金」に戻し、入金確認から売上に計上してください。")
            rel_map = {f"[{r['元データ']}] {bad_debt_label(r)}": (r["元データ"], r["元index"])
                       for _, r in bad.iterrows()}
            rel_picked = st.multiselect("解除する行", list(rel_map.keys()), key="bad_release_pick")
            if rel_picked and st.button(f"↩️ 選択した {len(rel_picked)} 件を解除", key="bad_release_btn"):
                for src_label, idx in [rel_map[l] for l in rel_picked]:
                    key = "master_data" if src_label == "CSV取込" else "invoice_data"
                    unset_bad_debt(key, [idx])
                save_state()
                _rebuild_cache()
                st.success(f"{len(rel_picked)} 件の未入金確定を解除しました")
                st.rerun()

    # ── 未入金から確定する ──
    with tab_add:
        st.subheader("未入金のまま残っているデータ")
        st.caption("CSV取込分（銀行振込など入金確認待ち）と請求書分の未入金をまとめて表示します。")

        sources = []
        for label, key in (("CSV取込", "master_data"), ("請求書", "invoice_data")):
            df_src = st.session_state.get(key)
            if df_src is None or df_src.empty or "確認済み" not in df_src.columns:
                continue
            sub = df_src[(df_src["確認済み"] == False) & (~is_bad_debt(df_src))].copy()
            if sub.empty:
                continue
            sub["元データ"] = label
            sub["元index"]  = sub.index
            sub["_key"]     = key
            sources.append(sub)

        if not sources:
            st.success("未入金のデータはありません。")
        else:
            unpaid = pd.concat(sources, ignore_index=True)
            st.info(f"未入金: {len(unpaid)} 件 / 合計 {fmt_yen(unpaid['実売上'].sum())}")

            fc1, fc2 = st.columns(2)
            with fc1:
                f_store = st.multiselect("店舗で絞り込み", sorted(unpaid["店舗"].dropna().unique().tolist()),
                                         key="bad_add_store")
            with fc2:
                f_month = st.multiselect("月で絞り込み", sorted(unpaid["月"].dropna().unique().tolist()),
                                         key="bad_add_month")
            view = unpaid
            if f_store:
                view = view[view["店舗"].isin(f_store)]
            if f_month:
                view = view[view["月"].isin(f_month)]

            st.dataframe(
                view[[c for c in ["元データ", "請求書番号", "予約ID", "月", "利用日", "店舗", "顧客名",
                                  "決済方法", "実売上", "入金ステータス"] if c in view.columns]]
                    .style.format({"実売上": fmt_yen}),
                hide_index=True, use_container_width=True)

            st.divider()
            add_map    = {f"[{r['元データ']}] {bad_debt_label(r)}": (r["_key"], r["元index"])
                          for _, r in view.iterrows()}
            add_amounts = {f"[{r['元データ']}] {bad_debt_label(r)}": float(r["実売上"] or 0)
                          for _, r in view.iterrows()}
            picked = st.multiselect("未入金確定にする行を選択", list(add_map.keys()), key="bad_add_pick")
            ac1, ac2 = st.columns([1, 2])
            with ac1:
                add_date = st.date_input("確定日", value=datetime.now().date(), key="bad_add_date")
            with ac2:
                add_reason = st.text_input("理由・メモ（任意）", placeholder="例: 連絡つかず／督促3回", key="bad_add_reason")

            if picked:
                sel_amount = sum(add_amounts[l] for l in picked)
                st.warning(f"選択中: {len(picked)} 件 / 合計 {fmt_yen(sel_amount)} を未入金確定にします（売上には計上されません）")
            if picked and st.button(f"🚫 選択した {len(picked)} 件を未入金確定にする", key="bad_add_btn"):
                grouped = {}
                for src_key, idx in [add_map[l] for l in picked]:
                    grouped.setdefault(src_key, []).append(idx)
                total = 0
                for src_key, idxs in grouped.items():
                    total += set_bad_debt(src_key, idxs, add_date, add_reason)
                save_state()
                _rebuild_cache()
                st.success(f"{total} 件を未入金確定にしました")
                st.rerun()


# ════════════════════════════════════════════════════════════════════════════
# ⚙️ 設定
# ════════════════════════════════════════════════════════════════════════════
elif page == "⚙️ 設定":
    st.title("⚙️ 設定")

    tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs(
        ["🏢 店舗管理", "💳 手数料設定", "💰 固定費設定", "🌐 事業全体経費",
         "🔗 店舗名マッピング", "📑 CSV形式", "📆 カレンダー連携"])

    with tab1:
        st.subheader("店舗名の管理")
        stores_text = st.text_area("店舗名（1行1店舗）", value="\n".join(st.session_state.stores), height=150)
        if st.button("店舗名を保存", key="save_stores"):
            new_stores = [s.strip() for s in stores_text.splitlines() if s.strip()]
            st.session_state.stores = new_stores
            save_state()
            st.success(f"✅ {len(new_stores)} 店舗を登録しました")

    with tab2:
        st.subheader("プラットフォーム手数料率 (%)")
        st.caption("CSVに手取り（振込額）の列がある媒体は、CSVの実額を優先して手数料を計算します。"
                   "列が無い媒体（よやクル・よやっぴん・カシカシ等）はここの料率で計算します。"
                   "upnow は料率のほかに、予約1件ごとに99円を引きます。")
        new_fees = dict(st.session_state.platform_fees)
        for plat in all_platforms():
            new_fees[plat] = st.number_input(
                plat, value=float(st.session_state.platform_fees.get(
                    plat, DEFAULT_PLATFORM_FEES.get(plat, 30.0))),
                min_value=0.0, max_value=100.0, step=0.1, key=f"fee_{plat}",
            )
        if st.button("手数料を保存", key="save_fees"):
            st.session_state.platform_fees = new_fees
            save_state()
            st.success("✅ 手数料率を保存しました")

    with tab3:
        st.subheader("月別固定費の入力")
        c1, c2 = st.columns(2)
        with c1:
            sel_store = st.selectbox("店舗を選択", st.session_state.stores, key="fc_store")
        with c2:
            sel_month = st.selectbox("月を選択", MONTH_OPTIONS, index=MONTH_DEFAULT_INDEX, key="fc_month")

        cost_items = ["家賃", "光熱費", "人件費", "その他"]
        fc_key = f"{sel_store}_{sel_month}"
        existing_fc = st.session_state.fixed_costs.get(fc_key, {})
        cost_vals = {}
        for item in cost_items:
            cost_vals[item] = st.number_input(
                f"{item} (円)", value=float(existing_fc.get(item, 0)),
                min_value=0.0, step=1_000.0, format="%.0f",
                key=f"fc_{item}_{fc_key}",
            )
        fc_copy_to = st.multiselect(
            "同じ金額を他の月にも入れる（任意）", copy_target_months(sel_month),
            key=f"fc_copy_{fc_key}",
            help="家賃など毎月同じ固定費は、ここで月を選ぶとまとめて保存できます。",
        )
        _years = sorted({m[:4] for m in MONTH_OPTIONS})
        yc = st.columns(len(_years))
        for i, y in enumerate(_years):
            with yc[i]:
                st.button(f"{y}年の全12か月を選ぶ", key=f"fc_year_{y}_{fc_key}",
                          on_click=_select_year_months,
                          args=(f"fc_copy_{fc_key}", sel_month, y))

        if st.button("固定費を保存", key="save_fc"):
            targets = [sel_month] + [m for m in fc_copy_to if m != sel_month]
            for m in targets:
                st.session_state.fixed_costs[f"{sel_store}_{m}"] = dict(cost_vals)
            save_state()
            st.success(f"✅ {sel_store} / {'、'.join(sorted(targets))} の固定費を保存"
                       f"（1か月の合計: {fmt_yen(sum(cost_vals.values()))}）")

        if st.session_state.fixed_costs:
            st.divider()
            st.subheader("登録済み固定費一覧")
            fc_rows = []
            for k, v in st.session_state.fixed_costs.items():
                store_k, month_k = k.rsplit("_", 1)
                row = {"店舗": store_k, "月": month_k}
                row.update(v)
                row["合計"] = sum(v.values())
                fc_rows.append(row)
            st.dataframe(pd.DataFrame(fc_rows).sort_values(["店舗", "月"]), use_container_width=True)

    with tab4:
        st.subheader("事業全体の月別経費")
        st.caption("どの店舗にも属さない経費（プラットフォーム費・備品・LINE等）を月ごとに入力します。")

        sel_month_b = st.selectbox("月を選択", MONTH_OPTIONS, index=MONTH_DEFAULT_INDEX, key="bc_month")
        bc_key = sel_month_b
        existing_bc = st.session_state.business_costs.get(bc_key, {})

        st.markdown("**経費項目を入力**")
        bc_items = ["よやクル月額費用", "よやっぴん月額費用", "カシカシ月額費用",
                    "備品費", "公式LINE", "広告費", "その他"]
        bc_vals = {}
        cols = st.columns(2)
        for i, item in enumerate(bc_items):
            with cols[i % 2]:
                bc_vals[item] = st.number_input(
                    f"{item} (円)",
                    value=float(existing_bc.get(item, 0)),
                    min_value=0.0, step=100.0, format="%.0f",
                    key=f"bc_{item}_{bc_key}",
                )

        st.markdown("**カスタム項目**")
        custom_label = st.text_input("項目名（独自）", key=f"bc_custom_label_{bc_key}", placeholder="例: 税理士費用")
        custom_val   = st.number_input("金額 (円)", min_value=0.0, step=100.0, format="%.0f", key=f"bc_custom_val_{bc_key}")
        if custom_label.strip():
            bc_vals[custom_label.strip()] = custom_val

        # 既存のカスタム項目を引き継ぐ
        for k, v in existing_bc.items():
            if k not in bc_vals:
                bc_vals[k] = v

        bc_copy_to = st.multiselect(
            "同じ金額を他の月にも入れる（任意）", copy_target_months(sel_month_b),
            key=f"bc_copy_{bc_key}",
            help="月額費用など毎月同じ経費は、ここで月を選ぶとまとめて保存できます。",
        )
        _years_b = sorted({m[:4] for m in MONTH_OPTIONS})
        ybc = st.columns(len(_years_b))
        for i, y in enumerate(_years_b):
            with ybc[i]:
                st.button(f"{y}年の全12か月を選ぶ", key=f"bc_year_{y}_{bc_key}",
                          on_click=_select_year_months,
                          args=(f"bc_copy_{bc_key}", sel_month_b, y))

        if st.button("事業全体経費を保存", key="save_bc"):
            saved = {k: v for k, v in bc_vals.items() if v > 0}
            targets = [sel_month_b] + [m for m in bc_copy_to if m != sel_month_b]
            for m in targets:
                st.session_state.business_costs[m] = dict(saved)
            save_state()
            st.success(f"✅ {'、'.join(sorted(targets))} の事業全体経費を保存"
                       f"（1か月の合計: {fmt_yen(sum(saved.values()))}）")

        if st.session_state.business_costs:
            st.divider()
            st.subheader("登録済み事業全体経費")
            bc_rows = []
            for m, v in sorted(st.session_state.business_costs.items()):
                row = {"月": m}
                row.update(v)
                row["合計"] = sum(v.values())
                bc_rows.append(row)
            st.dataframe(pd.DataFrame(bc_rows).fillna(0), use_container_width=True)

    with tab5:
        st.subheader("プラットフォーム別 店舗名マッピング")
        st.caption("CSV上の店舗名 → 正式店舗名 に変換します。")
        new_mapping = dict(st.session_state.store_mapping)
        for plat in all_platforms():
            st.markdown(f"**{plat}**")
            for store in st.session_state.stores:
                pname = st.text_input(
                    f"「{store}」に対応する {plat} 上の名前",
                    value=new_mapping.get(f"{plat}_{store}", ""),
                    key=f"map_{plat}_{store}",
                )
                if pname.strip():
                    new_mapping[f"{plat}_{pname.strip()}"] = store
        if st.button("マッピングを保存", key="save_mapping"):
            st.session_state.store_mapping = new_mapping
            save_state()
            st.success("✅ マッピングを保存しました")

        st.divider()
        if st.button("🔄 既存データにマッピングを再適用", key="remap_existing"):
            mapping = st.session_state.store_mapping
            def remap_df(df):
                if df.empty or "店舗" not in df.columns or "プラットフォーム" not in df.columns:
                    return df
                df = df.copy()
                df["店舗"] = df.apply(
                    lambda r: mapping.get(f"{r['プラットフォーム']}_{r['店舗']}", r["店舗"]), axis=1
                )
                return df
            st.session_state.master_data  = remap_df(st.session_state.master_data)
            st.session_state.invoice_data = remap_df(st.session_state.invoice_data)
            save_state()
            _rebuild_cache()
            st.success("✅ 既存データの店舗名を更新しました")
            st.rerun()
        if st.session_state.store_mapping:
            st.divider()
            rows = [{"プラットフォーム上の名前": k.split("_", 1)[1],
                     "プラットフォーム": k.split("_", 1)[0],
                     "正式店舗名": v}
                    for k, v in st.session_state.store_mapping.items()]
            st.dataframe(pd.DataFrame(rows), use_container_width=True)

    with tab6:
        st.subheader("CSV形式（列マッピング）の管理")
        st.caption("よやクル・インスタベース・スペースマーケットは組込み済みです。"
                   "よやっぴん・カシカシなど新しい媒体は、「データ取込」でCSVをアップロードすると"
                   "列を割り当てる画面が出て、ここに登録されます。")

        st.markdown("**組込み形式（変更不可）**")
        st.dataframe(
            pd.DataFrame([{"媒体": p, "判別に使う列": "、".join(s["signature"])}
                          for p, s in PLATFORM_SCHEMAS.items()]),
            hide_index=True, use_container_width=True,
        )

        st.divider()
        st.markdown("**登録済みの追加形式**")
        formats = custom_schemas()
        if not formats:
            st.info("追加登録された形式はまだありません。"
                    "よやっぴん／カシカシのCSVを「データ取込」からアップロードして登録してください。")
        else:
            label_map = {f: label for f, label, _ in SCHEMA_FIELDS}
            for plat, sch in formats.items():
                with st.expander(f"📑 {plat}", expanded=False):
                    rows = [{"項目": label_map[f], "CSVの列": sch.get(f) or "（なし）"}
                            for f, _, _ in SCHEMA_FIELDS]
                    rows.append({"項目": "判別に使う列", "CSVの列": "、".join(sch.get("signature", []))})
                    if sch.get("bank_transfer_keywords"):
                        rows.append({"項目": "手動入金確認する決済方法",
                                     "CSVの列": "、".join(sch["bank_transfer_keywords"])})
                    if sch.get("usage_date_mmdd"):
                        rows.append({"項目": "利用日の年", "CSVの列": "支払日から補完（MM/DD形式）"})
                    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
                    if st.button(f"🗑 「{plat}」の形式を削除", key=f"del_fmt_{plat}"):
                        new_formats = dict(formats)
                        new_formats.pop(plat, None)
                        st.session_state.csv_formats = new_formats
                        save_state()
                        st.success(f"「{plat}」の形式を削除しました（取込済みの売上データは残ります）")
                        st.rerun()

    with tab7:
        st.subheader("Googleカレンダー連携（稼働率）")
        st.caption("各店舗のGoogleカレンダーの「iCal形式の非公開URL」を登録すると、「📆 稼働率」ページで"
                   "予約時間から稼働率を計算します。URLはGoogleカレンダー → 対象カレンダーの「設定と共有」→"
                   "「カレンダーの統合」→「iCal 形式の非公開URL」からコピーできます。")
        st.warning("非公開URLを知っている人は誰でも予定を閲覧できます。取り扱いに注意してください。"
                   "（Streamlitの secrets に `[calendar_urls]` として `店舗名 = \"URL\"` で登録することもできます）")

        cal_cfg = st.session_state.calendar
        store_cfgs = cal_cfg.get("stores", {})
        new_store_cfgs = {}
        for store in st.session_state.stores:
            sc = store_cfgs.get(store, {})
            with st.expander(f"🏪 {store}", expanded=bool(sc.get("urls"))):
                urls = st.text_area("iCal URL（複数ある場合は1行に1つ）", value=sc.get("urls", ""),
                                    key=f"cal_urls_{store}", height=80)
                c1, c2, c3 = st.columns(3)
                open_t  = c1.text_input("営業開始", value=sc.get("open", "09:00"), key=f"cal_open_{store}",
                                        help="HH:MM 形式")
                close_t = c2.text_input("営業終了", value=sc.get("close", "22:00"), key=f"cal_close_{store}",
                                        help="HH:MM 形式。24時間営業は 00:00〜00:00、日またぎは 10:00〜02:00 のように入力")
                closed = c3.multiselect("定休日", occ.WEEKDAYS_JA,
                                        default=[occ.WEEKDAYS_JA[i] for i in sc.get("closed_weekdays", [])],
                                        key=f"cal_closed_{store}")
                title_filter = st.text_input(
                    "予定タイトルの絞り込み（任意）", value=sc.get("title_filter", ""),
                    key=f"cal_filter_{store}",
                    help="複数店舗で同じカレンダーを使っている場合、タイトルにこの文字を含む予定だけを対象にします")
                new_store_cfgs[store] = {
                    "urls": urls.strip(), "open": open_t.strip(), "close": close_t.strip(),
                    "closed_weekdays": [occ.WEEKDAYS_JA.index(d) for d in closed],
                    "title_filter": title_filter.strip(),
                }

        st.divider()
        st.markdown("**除外する予定（清掃・ブロック等）**")
        kw_text = st.text_area(
            "タイトルにこの言葉を含む予定は「予約」として数えません（1行に1つ）",
            value="\n".join(cal_cfg.get("exclude_keywords", occ.DEFAULT_EXCLUDE_KEYWORDS)),
            height=180, key="cal_exclude_kw")

        if st.button("カレンダー設定を保存", key="save_calendar"):
            errors = []
            for store, sc in new_store_cfgs.items():
                for label, v in [("営業開始", sc["open"]), ("営業終了", sc["close"])]:
                    try:
                        mins = occ.parse_hhmm(v)
                        if not 0 <= mins <= 24 * 60:
                            raise ValueError
                    except Exception:
                        errors.append(f"{store} の{label}「{v}」が HH:MM 形式ではありません")
            if errors:
                for e in errors:
                    st.error(e)
            else:
                st.session_state.calendar = {
                    "stores": new_store_cfgs,
                    "exclude_keywords": [k.strip() for k in kw_text.splitlines() if k.strip()],
                }
                save_state()
                st.cache_data.clear()
                st.success("✅ カレンダー設定を保存しました")


# ════════════════════════════════════════════════════════════════════════════
# 📈 損益レポート
# ════════════════════════════════════════════════════════════════════════════
elif page == "📈 損益レポート":
    st.title("📈 損益レポート")

    df = get_confirmed_data()
    if df is None:
        st.warning("確認済みデータがありません。データ取込・請求書管理から登録してください。")
        st.stop()

    _md_pl = st.session_state.master_data
    pending_count = int(((_md_pl["確認済み"] == False) & (~is_bad_debt(_md_pl))).sum()) if not _md_pl.empty else 0
    if pending_count > 0:
        st.info(f"ℹ️ 銀行振込の入金未確認が {pending_count} 件あります。確認後に売上へ反映されます。")

    bad_pl = get_bad_debt_data()
    if bad_pl is not None:
        st.error(f"🚫 未入金確定（貸倒）: {len(bad_pl)} 件 / {fmt_yen(bad_pl['実売上'].sum())} "
                 "　※ 下記の損益には含まれていません（Excelには専用シートで出力されます）")

    monthly = (
        df.groupby(["月", "店舗"])
        .agg(売上=("売上", "sum"), 割引=("割引", "sum"), 返金=("返金", "sum"),
             実売上=("実売上", "sum"), 手数料=("手数料", "sum"), 手取り=("手取り", "sum"),
             件数=("売上", "count"))
        .reset_index()
    )

    if st.session_state.fixed_costs:
        fc_rows = []
        for k, v in st.session_state.fixed_costs.items():
            store_k, month_k = k.rsplit("_", 1)
            fc_rows.append({"月": month_k, "店舗": store_k, "固定費": sum(v.values())})
        monthly = monthly.merge(pd.DataFrame(fc_rows), on=["月", "店舗"], how="left")
    else:
        monthly["固定費"] = 0

    monthly["固定費"]   = monthly["固定費"].fillna(0)

    # クレジットカード経費（「経費にする」の明細だけ）。店舗に割り当てたものは店舗別にも計上
    _exp = st.session_state.get("expense_data", pd.DataFrame())
    card_inc = _exp[_exp["経費"] == True] if not _exp.empty and "経費" in _exp.columns else pd.DataFrame(columns=ce.EXPENSE_COLS)
    card_store = (card_inc[card_inc["店舗"] != ce.BUSINESS_WIDE]
                  .groupby(["月", "店舗"], as_index=False)["金額"].sum().rename(columns={"金額": "カード経費"}))
    monthly = monthly.merge(card_store, on=["月", "店舗"], how="left")
    monthly["カード経費"] = monthly["カード経費"].fillna(0)
    monthly["営業利益"] = monthly["手取り"] - monthly["固定費"] - monthly["カード経費"]

    total = (
        monthly.groupby("月")
        .agg(売上=("売上", "sum"), 割引=("割引", "sum"), 返金=("返金", "sum"),
             実売上=("実売上", "sum"), 手数料=("手数料", "sum"), 手取り=("手取り", "sum"),
             固定費=("固定費", "sum"), 件数=("件数", "sum"))
        .reset_index()
    )

    # 事業全体経費を月別に集計してtotalにマージ
    if st.session_state.business_costs:
        bc_rows = [{"月": m, "事業経費": sum(v.values())}
                   for m, v in st.session_state.business_costs.items()]
        total = total.merge(pd.DataFrame(bc_rows), on="月", how="left")
    else:
        total["事業経費"] = 0
    total["事業経費"] = total["事業経費"].fillna(0)
    card_month = card_inc.groupby("月", as_index=False)["金額"].sum().rename(columns={"金額": "カード経費"})
    total = total.merge(card_month, on="月", how="left")
    total["カード経費"] = total["カード経費"].fillna(0)
    total["営業利益"] = total["手取り"] - total["固定費"] - total["事業経費"] - total["カード経費"]

    tab_all, *tab_stores = st.tabs(["🌐 事業全体"] + st.session_state.stores)

    fmt_cols = {col: fmt_yen for col in ["売上", "割引", "返金", "実売上", "手数料", "手取り", "固定費", "事業経費", "カード経費", "営業利益"]}

    def show_table(df_view: pd.DataFrame):
        valid_fmt = {k: v for k, v in fmt_cols.items() if k in df_view.columns}
        styled = df_view.style.format(valid_fmt, na_rep="-")
        if "営業利益" in df_view.columns:
            styled = styled.map(color_profit, subset=["営業利益"])
        st.dataframe(styled, use_container_width=True)

    def pl_chart(df_view: pd.DataFrame, title: str, show_business_cost: bool = False):
        fig = go.Figure()
        fig.add_bar(x=df_view["月"], y=df_view["手取り"], name="手取り", marker_color="#4C9BE8")
        fig.add_bar(x=df_view["月"], y=df_view["固定費"], name="店舗固定費", marker_color="#F28B82")
        if show_business_cost and "事業経費" in df_view.columns:
            fig.add_bar(x=df_view["月"], y=df_view["事業経費"], name="事業全体経費", marker_color="#FBBC04")
        if "カード経費" in df_view.columns and df_view["カード経費"].sum():
            fig.add_bar(x=df_view["月"], y=df_view["カード経費"], name="カード経費", marker_color="#A142F4")
        fig.add_scatter(x=df_view["月"], y=df_view["営業利益"], name="営業利益",
                        mode="lines+markers", line=dict(color="#34A853", width=2))
        fig.update_layout(title=title, barmode="group", hovermode="x unified")
        st.plotly_chart(fig, use_container_width=True)

    with tab_all:
        st.subheader("事業全体 損益サマリー")
        c1, c2, c3, c4, c5, c6, c7 = st.columns(7)
        c1.metric("累計売上",     fmt_yen(total["売上"].sum()))
        c2.metric("累計返金",     fmt_yen(total["返金"].sum()))
        c3.metric("累計実売上",   fmt_yen(total["実売上"].sum()))
        c4.metric("累計店舗固定費", fmt_yen(total["固定費"].sum()))
        c5.metric("累計事業経費", fmt_yen(total["事業経費"].sum()))
        c6.metric("累計カード経費", fmt_yen(total["カード経費"].sum()))
        profit_all = total["営業利益"].sum()
        c7.metric("累計営業利益", fmt_yen(profit_all),
                  delta=("黒字" if profit_all >= 0 else "赤字"),
                  delta_color=("normal" if profit_all >= 0 else "inverse"))
        show_table(total[["月", "売上", "割引", "返金", "実売上", "手数料", "手取り", "固定費", "事業経費", "カード経費", "営業利益", "件数"]])
        if not card_inc.empty:
            st.caption("※ カード経費は「💳 カード経費」で「経費にする」にした明細です。"
                       "事業全体経費に手入力した分と同じ支払いを二重に計上していないか注意してください。")
        pl_chart(total, "事業全体 月別損益推移", show_business_cost=True)
        fig_cmp = px.bar(monthly, x="月", y="営業利益", color="店舗",
                         title="店舗別 営業利益比較", barmode="group")
        st.plotly_chart(fig_cmp, use_container_width=True)

    for i, store in enumerate(st.session_state.stores):
        with tab_stores[i]:
            st.subheader(f"{store} 損益")
            sd = monthly[monthly["店舗"] == store].copy()
            if sd.empty:
                st.info(f"{store} のデータはまだありません。")
                continue
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("累計売上",   fmt_yen(sd["売上"].sum()))
            c2.metric("累計返金",   fmt_yen(sd["返金"].sum()))
            c3.metric("累計実売上", fmt_yen(sd["実売上"].sum()))
            p = sd["営業利益"].sum()
            c4.metric("累計営業利益", fmt_yen(p),
                      delta=("黒字" if p >= 0 else "赤字"),
                      delta_color=("normal" if p >= 0 else "inverse"))
            show_table(sd[["月", "売上", "割引", "返金", "実売上", "手数料", "手取り", "固定費", "カード経費", "営業利益", "件数"]])
            pl_chart(sd, f"{store} 月別損益推移")

    st.divider()
    if st.button("📥 Excelレポートを生成"):
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            total.to_excel(writer,   sheet_name="事業全体損益", index=False)
            monthly.to_excel(writer, sheet_name="店舗別損益",   index=False)
            df.to_excel(writer,      sheet_name="明細データ",   index=False)
            if not card_inc.empty:
                card_inc.drop(columns=["明細ID"], errors="ignore").to_excel(writer, sheet_name="カード経費明細", index=False)
            # 未入金確定（貸倒）は売上に含めないので、参考として別シートに出力する
            if bad_pl is not None:
                bad_cols = [c for c in ["元データ", "請求書番号", "予約ID", "月", "利用日", "店舗", "顧客名",
                                        "プラットフォーム", "決済方法", "実売上", "未入金確定日",
                                        "未入金確定理由", "備考"] if c in bad_pl.columns]
                bad_pl[bad_cols].to_excel(writer, sheet_name="未入金確定_明細", index=False)
                (bad_pl.groupby(["月", "店舗"])
                       .agg(件数=("実売上", "count"), 未入金確定額=("実売上", "sum"))
                       .reset_index()
                       .to_excel(writer, sheet_name="未入金確定_サマリー", index=False))
        st.download_button(
            label="📊 Excelをダウンロード",
            data=buf.getvalue(),
            file_name=f"studio_report_{datetime.now().strftime('%Y%m%d')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # ── 銀行提出用 PDF ──
    st.divider()
    st.subheader("🏦 銀行提出用 PDF")
    st.caption("上の損益と同じ数字で、期間合計・店舗別・月別推移をまとめた報告書を作ります。")
    pdf_months = sorted(total["月"].dropna().astype(str).unique())
    if pdf_months:
        # 年度の始まり（4月）があれば初期値にする
        april = [m for m in pdf_months if m.endswith("-04")]
        p_start, p_end = st.select_slider("対象期間", options=pdf_months,
                                          value=(april[-1] if april else pdf_months[0], pdf_months[-1]),
                                          key="bank_pdf_range")
        p_company = st.text_input("事業者名（表紙に記載）", value=st.session_state.get("_tenant_name") or "",
                                  key="bank_pdf_company")
        pdf_notes = []
        if pending_count:
            pdf_notes.append(f"作成時点で入金確認待ちの銀行振込が {pending_count} 件あり、上記に含んでいません。")
        if st.button("📄 PDFを作成", key="bank_pdf_build"):
            st.session_state._bank_pdf = bank_report.build_pdf(
                total, monthly, list(st.session_state.stores), p_start, p_end, p_company, pdf_notes)
            st.session_state._bank_pdf_name = f"売上損益報告書_{p_start}_{p_end}.pdf"
        if st.session_state.get("_bank_pdf"):
            st.download_button("⬇️ PDFをダウンロード", data=st.session_state._bank_pdf,
                               file_name=st.session_state._bank_pdf_name, mime="application/pdf",
                               key="bank_pdf_dl")


# ════════════════════════════════════════════════════════════════════════════
# 📆 稼働率（Googleカレンダー連携）
# ════════════════════════════════════════════════════════════════════════════
elif page == "📆 稼働率":
    st.title("📆 稼働率")
    st.caption("Googleカレンダーの予定から、清掃・ブロック等を除いた純粋な予約時間で稼働率を計算します。")

    @st.cache_data(ttl=600, show_spinner=False)
    def _fetch_ics_cached(url: str) -> bytes:
        return occ.fetch_ics(url)

    cal_cfg = st.session_state.calendar
    exclude_kw = cal_cfg.get("exclude_keywords", occ.DEFAULT_EXCLUDE_KEYWORDS)
    try:   # secrets の URL はログイン導入前からの会社（既存データ）専用
        secret_urls = dict(st.secrets.get("calendar_urls", {})) if _is_legacy() else {}
    except Exception:
        secret_urls = {}

    store_cfgs = {}
    for store in st.session_state.stores:
        sc = dict(cal_cfg.get("stores", {}).get(store, {}))
        urls = [u.strip() for u in sc.get("urls", "").splitlines() if u.strip()]
        if secret_urls.get(store):
            urls.append(str(secret_urls[store]).strip())
        if urls:
            sc["url_list"] = list(dict.fromkeys(urls))
            store_cfgs[store] = sc

    if not store_cfgs:
        st.info("カレンダーが登録されていません。「⚙️ 設定」→「📆 カレンダー連携」で"
                "各店舗のGoogleカレンダー（iCal形式の非公開URL）を登録してください。")
        st.stop()

    # ── 期間 ──
    today = date.today()
    month_start = today.replace(day=1)
    prev_end = month_start - timedelta(days=1)
    c_p, c_r = st.columns([5, 1])
    with c_p:
        preset = st.radio("期間", ["今月", "先月", "直近30日", "直近90日", "今年", "カスタム"],
                          horizontal=True, key="occ_period", label_visibility="collapsed")
    with c_r:
        if st.button("🔄 再取得", help="カレンダーを今すぐ読み込み直します（通常は10分間キャッシュ）"):
            _fetch_ics_cached.clear()
    if preset == "今月":
        p_start, p_end = month_start, today
    elif preset == "先月":
        p_start, p_end = prev_end.replace(day=1), prev_end
    elif preset == "直近30日":
        p_start, p_end = today - timedelta(days=29), today
    elif preset == "直近90日":
        p_start, p_end = today - timedelta(days=89), today
    elif preset == "今年":
        p_start, p_end = date(today.year, 1, 1), today
    else:
        rng = st.date_input("対象期間", value=(month_start, today), key="occ_custom")
        if not isinstance(rng, (list, tuple)) or len(rng) != 2:
            st.info("開始日と終了日を選んでください。")
            st.stop()
        p_start, p_end = rng
    st.caption(f"対象期間: **{p_start} 〜 {p_end}**（{(p_end - p_start).days + 1} 日間）")

    # ── 店舗ごとに取得・集計 ──
    daily_frames, hourly_frames, detail_frames = [], [], []
    with st.spinner("カレンダーを読み込み中..."):
        for store, sc in store_cfgs.items():
            events = []
            try:
                for url in sc["url_list"]:
                    events += occ.parse_events(_fetch_ics_cached(url), p_start, p_end)
            except Exception as e:
                st.error(f"{store}: カレンダーを読み込めませんでした（{type(e).__name__}: {e}）。"
                         "URLが「iCal形式の非公開URL」になっているか確認してください。")
                continue
            daily, hourly, detail = occ.compute_occupancy(
                events, p_start, p_end, sc.get("open", "09:00"), sc.get("close", "22:00"),
                exclude_kw, sc.get("closed_weekdays", []), sc.get("title_filter", ""))
            for f in (daily, hourly, detail):
                f.insert(0, "店舗", store)
            daily_frames.append(daily)
            hourly_frames.append(hourly)
            detail_frames.append(detail)

    if not daily_frames:
        st.stop()
    daily_all  = pd.concat(daily_frames,  ignore_index=True)
    hourly_all = pd.concat(hourly_frames, ignore_index=True)
    detail_all = pd.concat(detail_frames, ignore_index=True)

    # ── サマリー ──
    sum_cols = ["営業(分)", "予約(分)", "除外(分)", "予約件数"]
    tot = daily_all[sum_cols].sum()
    r1, r2 = occ.rates(tot["予約(分)"], tot["営業(分)"], tot["除外(分)"])
    st.divider()
    st.subheader("📌 全店舗の稼働率")
    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("実質稼働率", f"{r2:.1f}%" if r2 is not None else "-",
              help="予約時間 ÷（営業時間 − 清掃・ブロック等の時間）")
    k2.metric("稼働率（営業時間ベース）", f"{r1:.1f}%" if r1 is not None else "-",
              help="予約時間 ÷ 営業時間")
    k3.metric("予約時間", f"{tot['予約(分)'] / 60:,.1f} h")
    k4.metric("清掃等（除外）", f"{tot['除外(分)'] / 60:,.1f} h")
    k5.metric("予約件数", f"{int(tot['予約件数']):,} 件")
    st.caption("※ 同じ時間帯の予約が重複していても1回分として数えます。終日の予定は集計対象外です。")

    by_store = occ.add_rate_cols(daily_all.groupby("店舗", as_index=False)[sum_cols].sum())
    # 売上データがあれば、予約1時間あたりの売上も出す。
    # 予約時間は入金と関係なく発生するので、入金待ち（請求書払い・振込待ちなど）も含め、
    # 未入金確定（貸倒）だけを除く。請求書は「利用日」に請求日が入っているため「対象月」で期間に含める。
    sales_df = get_all_data()
    inv_by_store = None
    if sales_df is not None and "利用日" in sales_df.columns:
        sales_df = sales_df[~is_bad_debt(sales_df)]
        ud = pd.to_datetime(sales_df["利用日"], errors="coerce")
        in_date = (ud >= pd.Timestamp(p_start)) & (ud < pd.Timestamp(p_end) + pd.Timedelta(days=1))
        is_inv = (sales_df["データ種別"] == "請求書") if "データ種別" in sales_df.columns \
            else pd.Series(False, index=sales_df.index)
        period_months = pd.period_range(p_start, p_end, freq="M").strftime("%Y-%m").tolist()
        in_month = sales_df["月"].isin(period_months) if "月" in sales_df.columns else in_date
        in_p = sales_df[(is_inv & in_month) | (~is_inv & in_date)]
        sales_by_store = in_p.groupby("店舗")["売上"].sum()
        by_store["売上"] = by_store["店舗"].map(sales_by_store).fillna(0)
        inv_p = in_p[is_inv.loc[in_p.index]]
        if not inv_p.empty:
            by_store["うち請求書"] = by_store["店舗"].map(inv_p.groupby("店舗")["売上"].sum()).fillna(0)
            inv_by_store = inv_p
        by_store["予約1hあたり売上"] = (by_store["売上"] / by_store["予約(h)"].where(by_store["予約(h)"] > 0)).round(0)
    show = ["店舗", "実質稼働率(%)", "稼働率(%)", "予約(h)", "除外(h)", "営業(h)", "予約件数"] + \
           [c for c in ["売上", "うち請求書", "予約1hあたり売上"] if c in by_store.columns]
    fmt = {"実質稼働率(%)": "{:.1f}%", "稼働率(%)": "{:.1f}%", "予約(h)": "{:,.1f}",
           "除外(h)": "{:,.1f}", "営業(h)": "{:,.1f}"}
    for c in ["売上", "うち請求書", "予約1hあたり売上"]:
        if c in by_store.columns:
            fmt[c] = lambda v: fmt_yen(v) if pd.notna(v) else "-"
    st.dataframe(by_store[show].style.format(fmt, na_rep="-"), hide_index=True, use_container_width=True)
    if "売上" in by_store.columns:
        st.caption("※ 売上は入金待ちも含みます（未入金確定のみ除外）。請求書払いは請求書の「対象月」が"
                   "期間に含まれるものを計上しています。")
    if inv_by_store is not None:
        with st.expander(f"📄 この期間に計上した請求書（{len(inv_by_store)} 件）"):
            inv_cols = [c for c in ["店舗", "月", "請求書番号", "顧客名", "売上", "入金ステータス"]
                        if c in inv_by_store.columns]
            st.dataframe(inv_by_store[inv_cols].style.format({"売上": fmt_yen}),
                         hide_index=True, use_container_width=True)

    # ── グラフ ──
    basis = st.radio("グラフの基準", ["実質稼働率(%)", "稼働率(%)"], horizontal=True, key="occ_basis",
                     help="実質稼働率 = 清掃・ブロック等の時間を貸出可能時間から除いたもの")
    store_opts = ["全店舗"] + list(store_cfgs.keys())
    sel = st.selectbox("店舗", store_opts, key="occ_store")
    d_sel = daily_all if sel == "全店舗" else daily_all[daily_all["店舗"] == sel]
    h_sel = hourly_all if sel == "全店舗" else hourly_all[hourly_all["店舗"] == sel]
    det_sel = detail_all if sel == "全店舗" else detail_all[detail_all["店舗"] == sel]

    t_trend, t_wd, t_heat, t_list = st.tabs(["📈 推移", "📅 曜日別", "🕒 時間帯×曜日", "📋 予定一覧"])

    with t_trend:
        d_tr = d_sel.copy()
        d_tr["日付"] = pd.to_datetime(d_tr["日付"])
        long_range = (p_end - p_start).days > 62
        d_tr["期間"] = d_tr["日付"].dt.to_period("M").dt.to_timestamp() if long_range else d_tr["日付"]
        trend = occ.add_rate_cols(d_tr.groupby(["期間", "店舗"], as_index=False)[sum_cols].sum())
        fig = px.line(trend, x="期間", y=basis, color="店舗", markers=True,
                      title=f"{'月別' if long_range else '日別'} {basis.replace('(%)', '')}")
        fig.update_yaxes(ticksuffix="%", rangemode="tozero")
        st.plotly_chart(fig, use_container_width=True)

    with t_wd:
        d_wd = d_sel.copy()
        d_wd["曜日"] = pd.to_datetime(d_wd["日付"]).dt.weekday.map(lambda i: occ.WEEKDAYS_JA[i])
        wd = occ.add_rate_cols(d_wd.groupby(["曜日", "店舗"], as_index=False)[sum_cols].sum())
        fig = px.bar(wd, x="曜日", y=basis, color="店舗", barmode="group",
                     category_orders={"曜日": occ.WEEKDAYS_JA}, title=f"曜日別 {basis.replace('(%)', '')}")
        fig.update_yaxes(ticksuffix="%", rangemode="tozero")
        st.plotly_chart(fig, use_container_width=True)

    with t_heat:
        if h_sel.empty:
            st.info("営業時間帯のデータがありません。")
        else:
            hm = occ.add_rate_cols(h_sel.groupby(["曜日", "時"], as_index=False)[["営業(分)", "予約(分)", "除外(分)"]].sum())
            piv = hm.pivot(index="曜日", columns="時", values=basis).reindex(
                [d for d in occ.WEEKDAYS_JA if d in hm["曜日"].unique()])
            fig = px.imshow(piv, color_continuous_scale="Blues", zmin=0, zmax=100, aspect="auto",
                            labels={"x": "時", "y": "曜日", "color": "%"},
                            title=f"時間帯×曜日 {basis.replace('(%)', '')}（{sel}）", text_auto=".0f")
            st.plotly_chart(fig, use_container_width=True)

    with t_list:
        st.caption("分類が正しいか確認できます。清掃などが「予約」になっている場合は、"
                   "「⚙️ 設定」→「📆 カレンダー連携」の除外キーワードに追加してください。")
        kinds = st.multiselect("分類", ["予約", "除外", "終日（対象外）"],
                               default=["予約", "除外", "終日（対象外）"], key="occ_kinds")
        lst = det_sel[det_sel["分類"].isin(kinds)].sort_values("開始")
        st.caption(f"{len(lst):,} 件")
        st.dataframe(lst[["店舗", "開始", "終了", "タイトル", "分類", "時間(h)"]],
                     hide_index=True, use_container_width=True)


# ════════════════════════════════════════════════════════════════════════════
# 👥 顧客分析
# ════════════════════════════════════════════════════════════════════════════
elif page == "👥 顧客分析":
    st.title("👥 顧客分析")

    df = get_confirmed_data()
    if df is None or "顧客名" not in df.columns:
        st.warning("データがありません。")
        st.stop()

    # 店舗で絞り込む（設定の店舗 ∪ データに実在する店舗）
    data_stores = [s for s in df["店舗"].dropna().astype(str).unique() if s.strip()]
    store_opts  = [s for s in st.session_state.stores if s in data_stores] + \
                  [s for s in data_stores if s not in st.session_state.stores]
    sel_store = st.selectbox("店舗", ["全店舗"] + store_opts, key="cust_store",
                             help="店舗を選ぶと、その店舗での利用だけで顧客数・リピート率などを集計します。")
    if sel_store != "全店舗":
        df = df[df["店舗"] == sel_store]

    df_c = df[df["顧客名"].notna() & ~df["顧客名"].isin(["不明", ""])].copy()
    if df_c.empty:
        st.warning("顧客名のデータがありません。")
        st.stop()

    cust_stats = (
        df_c.groupby("顧客名")
        .agg(利用回数=("予約ID", "count"), 累計売上=("実売上", "sum"),
             利用店舗数=("店舗", "nunique"), 最終利用日=("利用日", "max"),
             初回利用日=("利用日", "min"))
        .reset_index()
        .sort_values("利用回数", ascending=False)
    )
    cust_stats["リピーター"] = cust_stats["利用回数"] > 1
    cust_stats["平均単価"]   = (cust_stats["累計売上"] / cust_stats["利用回数"]).round(0)

    total_customers  = len(cust_stats)
    repeat_customers = cust_stats["リピーター"].sum()
    repeat_rate      = repeat_customers / total_customers * 100 if total_customers else 0
    avg_visits       = cust_stats["利用回数"].mean()

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("総顧客数",     f"{total_customers:,} 人")
    c2.metric("リピーター数", f"{repeat_customers:,} 人")
    c3.metric("リピート率",   f"{repeat_rate:.1f} %")
    c4.metric("平均利用回数", f"{avg_visits:.1f} 回")

    st.divider()

    tab1, tab2, tab3, tab_plat, tab4 = st.tabs(
        ["📊 ランキング", "📅 月別推移", "🗺️ 利用傾向", "📱 予約サイト別", "📋 顧客一覧"])

    with tab1:
        c1, c2 = st.columns(2)
        with c1:
            top_v = cust_stats.nlargest(20, "利用回数")
            fig = px.bar(top_v, x="利用回数", y="顧客名", orientation="h",
                         color="利用回数", color_continuous_scale="Blues", title="利用回数 TOP20")
            fig.update_layout(yaxis={"categoryorder": "total ascending"})
            st.plotly_chart(fig, use_container_width=True)
        with c2:
            top_s = cust_stats.nlargest(20, "累計売上")
            fig2 = px.bar(top_s, x="累計売上", y="顧客名", orientation="h",
                          color="累計売上", color_continuous_scale="Greens", title="累計売上 TOP20")
            fig2.update_layout(yaxis={"categoryorder": "total ascending"})
            st.plotly_chart(fig2, use_container_width=True)

    with tab2:
        first_visit = df_c.groupby("顧客名")["月"].min().rename("初回月")
        df_c2 = df_c.merge(first_visit, on="顧客名")
        df_c2["顧客区分"] = df_c2.apply(lambda r: "新規" if r["月"] == r["初回月"] else "リピーター", axis=1)
        monthly_type = (
            df_c2.groupby(["月", "顧客区分"])
            .agg(人数=("顧客名", "nunique"), 売上=("実売上", "sum"))
            .reset_index()
        )
        c1, c2 = st.columns(2)
        with c1:
            fig = px.bar(monthly_type, x="月", y="人数", color="顧客区分",
                         title="月別 新規/リピーター 人数",
                         color_discrete_map={"新規": "#4C9BE8", "リピーター": "#34A853"})
            st.plotly_chart(fig, use_container_width=True)
        with c2:
            fig2 = px.bar(monthly_type, x="月", y="売上", color="顧客区分",
                          title="月別 新規/リピーター 売上",
                          color_discrete_map={"新規": "#4C9BE8", "リピーター": "#34A853"})
            st.plotly_chart(fig2, use_container_width=True)

    with tab3:
        c1, c2 = st.columns(2)
        with c1:
            fig = px.histogram(cust_stats, x="利用回数", nbins=20, title="利用回数の分布",
                               color_discrete_sequence=["#4C9BE8"])
            st.plotly_chart(fig, use_container_width=True)
        with c2:
            store_cust = df_c.groupby("店舗")["顧客名"].nunique().reset_index().rename(columns={"顧客名": "顧客数"})
            fig2 = px.bar(store_cust, x="店舗", y="顧客数", title="店舗別 利用顧客数", color="店舗")
            st.plotly_chart(fig2, use_container_width=True)

        if "利用日" in df_c.columns:
            df_c["曜日"] = pd.to_datetime(df_c["利用日"], errors="coerce").dt.day_name()
            weekday_order = ["Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"]
            weekday_jp    = {"Monday":"月","Tuesday":"火","Wednesday":"水","Thursday":"木",
                             "Friday":"金","Saturday":"土","Sunday":"日"}
            wk = df_c.groupby("曜日").size().reindex(weekday_order).reset_index(name="件数")
            wk["曜日JP"] = wk["曜日"].map(weekday_jp)
            fig3 = px.bar(wk, x="曜日JP", y="件数", title="曜日別 利用件数",
                          color="件数", color_continuous_scale="Oranges")
            st.plotly_chart(fig3, use_container_width=True)

    with tab_plat:
        st.caption("「初回の予約サイト」＝その顧客が最初に予約したサイト。"
                   "リピート率は、そのサイトから来た顧客のうち2回以上利用した人の割合です"
                   "（2回目以降はどのサイト経由でも数えます）。")
        first_plat = (df_c.sort_values("利用日").groupby("顧客名")["プラットフォーム"].first()
                      .rename("初回の予約サイト"))
        cs = cust_stats.merge(first_plat, left_on="顧客名", right_index=True)
        plat_rep = (cs.groupby("初回の予約サイト")
                    .agg(顧客数=("顧客名", "count"), リピーター数=("リピーター", "sum"))
                    .reset_index())
        plat_rep["リピート率"] = (plat_rep["リピーター数"] / plat_rep["顧客数"] * 100).round(1)
        plat_rep["顧客構成比"] = (plat_rep["顧客数"] / plat_rep["顧客数"].sum() * 100).round(1)

        plat_bk = (df_c.groupby("プラットフォーム")
                   .agg(予約件数=("予約ID", "count"), 実売上=("実売上", "sum"))
                   .reset_index())
        plat_bk["件数構成比"] = (plat_bk["予約件数"] / plat_bk["予約件数"].sum() * 100).round(1)
        plat_bk["売上構成比"] = (plat_bk["実売上"] / plat_bk["実売上"].sum() * 100).round(1) \
            if plat_bk["実売上"].sum() else 0.0

        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**初回の予約サイト別 リピート率**")
            st.dataframe(plat_rep.sort_values("顧客数", ascending=False).style.format(
                {"リピート率": "{:.1f}%", "顧客構成比": "{:.1f}%"}),
                hide_index=True, use_container_width=True)
            fig = px.bar(plat_rep, x="初回の予約サイト", y="リピート率", text="リピート率",
                         title="初回の予約サイト別 リピート率（%）", color="初回の予約サイト")
            fig.update_traces(texttemplate="%{text:.1f}%")
            st.plotly_chart(fig, use_container_width=True)
        with c2:
            st.markdown("**予約サイト別 予約件数・売上の割合**")
            st.dataframe(plat_bk.sort_values("予約件数", ascending=False).style.format(
                {"実売上": fmt_yen, "件数構成比": "{:.1f}%", "売上構成比": "{:.1f}%"}),
                hide_index=True, use_container_width=True)
            st.plotly_chart(px.pie(plat_bk, values="予約件数", names="プラットフォーム",
                                   title="予約サイト別 予約件数の割合"),
                            use_container_width=True)

    with tab4:
        search = st.text_input("顧客名で検索", placeholder="名前を入力...")
        filtered = cust_stats[cust_stats["顧客名"].str.contains(search, na=False)] if search else cust_stats
        st.dataframe(filtered.style.format({"累計売上": fmt_yen, "平均単価": fmt_yen}),
                     use_container_width=True)
        st.divider()
        st.subheader("顧客詳細")
        sel_cust = st.selectbox("顧客を選択", cust_stats["顧客名"].tolist())
        if sel_cust:
            cust_detail = df_c[df_c["顧客名"] == sel_cust].sort_values("利用日", ascending=False)
            detail_cols = [c for c in ["予約ID", "利用日", "店舗", "プラットフォーム", "決済方法",
                                        "売上", "割引", "返金", "実売上"] if c in cust_detail.columns]
            st.dataframe(cust_detail[detail_cols], use_container_width=True)


# ════════════════════════════════════════════════════════════════════════════
# 🔍 予約検索
# ════════════════════════════════════════════════════════════════════════════
elif page == "🔍 予約検索":
    st.title("🔍 予約検索")

    df = get_all_data()
    if df is None:
        st.warning("データがありません。")
        st.stop()

    st.subheader("予約IDで検索")
    search_id = st.text_input("予約IDを入力", placeholder="例: o_PaRYwq0hS3yS0TqWPLCbzg")

    if search_id and "予約ID" in df.columns:
        result = df[df["予約ID"].astype(str).str.contains(search_id, case=False, na=False)]
        if result.empty:
            st.warning(f"「{search_id}」に該当する予約が見つかりませんでした。")
        else:
            st.success(f"{len(result)} 件 見つかりました")
            show_cols = [c for c in ["予約ID", "利用日", "顧客名", "店舗", "プラットフォーム",
                                      "決済方法", "売上", "割引", "返金", "実売上", "手取り", "確認済み"]
                         if c in result.columns]
            st.dataframe(result[show_cols], use_container_width=True)
            if "返金" in result.columns and result["返金"].sum() > 0:
                st.warning(f"⚠️ 返金あり（合計: {fmt_yen(result['返金'].sum())}）")

    st.divider()
    st.subheader("返金あり 予約一覧")
    if "返金" in df.columns:
        refunded = df[df["返金"] > 0].sort_values("利用日", ascending=False)
        if refunded.empty:
            st.info("返金のある予約はありません。")
        else:
            st.caption(f"返金あり件数: {len(refunded):,} 件　合計返金額: {fmt_yen(refunded['返金'].sum())}")
            show_cols = [c for c in ["予約ID", "利用日", "顧客名", "店舗", "プラットフォーム",
                                      "決済方法", "売上", "返金", "実売上"] if c in refunded.columns]
            st.dataframe(refunded[show_cols], use_container_width=True)


# ════════════════════════════════════════════════════════════════════════════
# 💳 カード経費
# ════════════════════════════════════════════════════════════════════════════
elif page == "💳 カード経費":
    st.title("💳 カード経費")
    st.caption("クレジットカードの明細CSVを取り込み、経費を集計します。私用など経費でない明細は"
               "「経費にする」のチェックを外すか、削除してください。経費は「📈 損益レポート」に反映されます。")
    if st.session_state.pop("_card_msg", None):
        st.success(st.session_state.pop("_card_msg_text", "保存しました"))

    exp = st.session_state.expense_data
    if exp is None or exp.empty:
        exp = pd.DataFrame(columns=ce.EXPENSE_COLS)
    store_opts = [ce.BUSINESS_WIDE] + list(st.session_state.stores)
    categories = list(dict.fromkeys(ce.EXPENSE_CATEGORIES + [c for c in exp["科目"].dropna().unique() if c]))

    t_imp, t_list, t_sum, t_rule = st.tabs(["📥 取り込み", "📋 明細・仕分け", "📊 集計", "⚙️ 自動仕分けルール"])

    # ── 取り込み ──
    with t_imp:
        st.markdown("カード会社のWeb明細から**CSVをダウンロード**して、ここに入れてください。"
                    "どのカード会社のCSVでも、日付・利用先・金額の列を自動で探します。")
        up = st.file_uploader("カード明細のCSV", type=["csv"], key="card_csv")
        if up is not None:
            rows = ce.read_rows(ce.decode_csv(up.getvalue()))
            if not rows:
                st.error("CSVの中身を読み取れませんでした。")
            else:
                hdr = ce.find_header(rows)
                df_raw = ce.to_frame(rows, hdr)
                sig = ce.signature(df_raw, hdr)
                saved = st.session_state.card_formats.get(sig, {})
                guess = ce.guess_columns(df_raw)
                for k in ("date", "desc", "amount"):
                    if saved.get(k) in df_raw.columns:
                        guess[k] = saved[k]
                with st.expander("CSVの中身（先頭）", expanded=False):
                    st.dataframe(df_raw.head(8), use_container_width=True)
                cols = list(df_raw.columns)

                def _ix(c):
                    return cols.index(c) if c in cols else 0

                c1, c2, c3 = st.columns(3)
                date_c = c1.selectbox("日付の列", cols, index=_ix(guess["date"]), key=f"cc_date_{sig}")
                desc_c = c2.selectbox("利用先の列", cols, index=_ix(guess["desc"]), key=f"cc_desc_{sig}")
                amt_c  = c3.selectbox("金額の列", cols, index=_ix(guess["amount"]), key=f"cc_amt_{sig}")
                card = st.text_input("カード名", value=saved.get("card", ""), key=f"cc_card_{sig}",
                                     placeholder="例: 楽天カード（事業用）",
                                     help="同じカード会社のCSVは、次回から列とカード名を覚えています")
                mapping = {"date": date_c, "desc": desc_c, "amount": amt_c}
                preview, skipped = ce.build_expenses(df_raw, mapping, card.strip() or "カード",
                                                     st.session_state.expense_rules)
                known = set(exp["明細ID"].astype(str)) | set(st.session_state.expense_deleted_ids)
                new = preview[~preview["明細ID"].isin(known)]
                st.write(f"読み取れた明細 **{len(preview)} 件**（新規 {len(new)} 件 ／ 取込済み・削除済み "
                         f"{len(preview) - len(new)} 件 ／ 日付か金額が読めない行 {skipped} 件）")
                if preview.empty:
                    st.warning("明細を読み取れませんでした。日付・金額の列の選び方を確認してください。")
                elif not new.empty:
                    st.dataframe(
                        new[["利用日", "利用先", "金額", "科目", "店舗", "経費"]].head(30)
                           .style.format({"金額": fmt_yen, "利用日": lambda d: f"{d:%Y/%m/%d}"}),
                        hide_index=True, use_container_width=True)
                    if not new["経費"].all():
                        st.caption(f"自動仕分けルールで {int((~new['経費']).sum())} 件を経費から除外しています。")
                if st.button(f"✅ {len(new)} 件を取り込む", key="card_import",
                             disabled=new.empty or not card.strip()):
                    st.session_state.card_formats[sig] = {**mapping, "card": card.strip()}
                    st.session_state.expense_data = pd.concat([exp, new], ignore_index=True) if not exp.empty else new
                    save_state()
                    st.session_state._card_msg = True
                    st.session_state._card_msg_text = (f"{card.strip()}: {len(new)} 件を取り込みました。"
                                                       "「📋 明細・仕分け」で経費でないものを外してください。")
                    st.rerun()
                if not card.strip():
                    st.caption("カード名を入力すると取り込めます。")

    # ── 明細・仕分け ──
    with t_list:
        if exp.empty:
            st.info("まだ明細がありません。「📥 取り込み」からCSVを取り込んでください。")
        else:
            months = sorted([m for m in exp["月"].dropna().unique() if m], reverse=True)
            f1, f2, f3 = st.columns([1, 1, 2])
            sel_m = f1.selectbox("月", ["すべて"] + months, key="ex_month")
            sel_card = f2.selectbox("カード", ["すべて"] + sorted(exp["カード"].dropna().unique()), key="ex_card")
            sel_kind = f3.radio("表示", ["すべて", "経費のみ", "除外のみ"], horizontal=True, key="ex_kind")
            view = exp
            if sel_m != "すべて":
                view = view[view["月"] == sel_m]
            if sel_card != "すべて":
                view = view[view["カード"] == sel_card]
            if sel_kind == "経費のみ":
                view = view[view["経費"] == True]
            elif sel_kind == "除外のみ":
                view = view[view["経費"] != True]
            view = view.sort_values("利用日", ascending=False)
            inc = view[view["経費"] == True]["金額"].sum()
            excl = view[view["経費"] != True]["金額"].sum()
            st.caption(f"表示中 {len(view):,} 件　経費 {fmt_yen(inc)}　除外 {fmt_yen(excl)}")

            edit_cols = ["経費", "利用日", "利用先", "金額", "カード", "科目", "店舗", "メモ"]
            ed_df = view[edit_cols].copy()
            ed_df["経費"] = ed_df["経費"].fillna(False).astype(bool)
            ed_df["メモ"] = ed_df["メモ"].fillna("").astype(str)
            ed_df.insert(0, "削除", False)
            ed_df.index = view["明細ID"].astype(str)
            edited = st.data_editor(
                ed_df, hide_index=True, use_container_width=True,
                key=f"ex_editor_{sel_m}_{sel_card}_{sel_kind}",
                disabled=["利用日", "利用先", "金額", "カード"],
                column_config={
                    "削除": st.column_config.CheckboxColumn("削除", help="チェックして保存すると明細から消えます（同じCSVを取り込み直しても戻りません）"),
                    "経費": st.column_config.CheckboxColumn("経費にする", help="外すと経費から除外（データは残ります）"),
                    "利用日": st.column_config.DateColumn("利用日", format="YYYY/MM/DD"),
                    "金額": st.column_config.NumberColumn("金額", format="¥%d"),
                    "科目": st.column_config.SelectboxColumn("科目", options=categories),
                    "店舗": st.column_config.SelectboxColumn("店舗", options=store_opts),
                    "メモ": st.column_config.TextColumn("メモ"),
                })
            cmp_cols = ["削除", "経費", "科目", "店舗", "メモ"]
            changed = edited[cmp_cols].astype(str).ne(ed_df[cmp_cols].astype(str)).any(axis=1)
            n_changed, n_del = int(changed.sum()), int(edited["削除"].sum())
            label = f"💾 変更を保存（{n_changed} 件" + (f"、うち削除 {n_del} 件" if n_del else "") + "）"
            if st.button(label, key="ex_save", disabled=n_changed == 0, type="primary"):
                full = st.session_state.expense_data.copy()
                full.index = full["明細ID"].astype(str)
                for mid in edited.index[changed]:
                    for c in ["経費", "科目", "店舗", "メモ"]:
                        full.at[mid, c] = edited.at[mid, c]
                del_ids = list(edited.index[edited["削除"] == True])
                if del_ids:
                    full = full.drop(index=del_ids)
                    st.session_state.expense_deleted_ids = list(dict.fromkeys(
                        list(st.session_state.expense_deleted_ids) + del_ids))
                st.session_state.expense_data = full.reset_index(drop=True)
                save_state()
                st.session_state._card_msg = True
                st.session_state._card_msg_text = f"{n_changed} 件の変更を保存しました。"
                st.rerun()

    # ── 集計 ──
    with t_sum:
        inc_df = exp[exp["経費"] == True] if not exp.empty else exp
        if inc_df.empty:
            st.info("経費の明細がまだありません。")
        else:
            excl_df = exp[exp["経費"] != True]
            c1, c2, c3 = st.columns(3)
            c1.metric("経費合計", fmt_yen(inc_df["金額"].sum()))
            c2.metric("経費の件数", f"{len(inc_df):,} 件")
            c3.metric("除外した金額", fmt_yen(excl_df["金額"].sum()))
            by_cat = inc_df.pivot_table(index="月", columns="科目", values="金額", aggfunc="sum", fill_value=0)
            by_cat["合計"] = by_cat.sum(axis=1)
            st.markdown("**月別 × 科目**")
            st.dataframe(by_cat.sort_index(ascending=False).style.format(fmt_yen), use_container_width=True)
            fig = px.bar(inc_df.groupby(["月", "科目"], as_index=False)["金額"].sum(),
                         x="月", y="金額", color="科目", title="月別のカード経費（科目別）")
            st.plotly_chart(fig, use_container_width=True)
            by_store = inc_df.pivot_table(index="月", columns="店舗", values="金額", aggfunc="sum", fill_value=0)
            st.markdown("**月別 × 店舗**（「事業全体」は店舗に割り当てていない経費）")
            st.dataframe(by_store.sort_index(ascending=False).style.format(fmt_yen), use_container_width=True)

    # ── 自動仕分けルール ──
    with t_rule:
        st.markdown("利用先にキーワードを含む明細を、取り込むときに自動で仕分けます（上のルールほど優先）。"
                    "私用でよく使うお店は「除外」にしておくと、毎回外す手間がなくなります。")
        rules_df = pd.DataFrame(st.session_state.expense_rules, columns=["キーワード", "処理", "科目", "店舗"])
        edited_rules = st.data_editor(
            rules_df, num_rows="dynamic", hide_index=True, use_container_width=True, key="ex_rules",
            column_config={
                "キーワード": st.column_config.TextColumn("キーワード（利用先に含む文字）", required=True),
                "処理": st.column_config.SelectboxColumn("処理", options=["経費", "除外"], required=True, default="経費"),
                "科目": st.column_config.SelectboxColumn("科目", options=categories),
                "店舗": st.column_config.SelectboxColumn("店舗", options=store_opts),
            })
        r1, r2 = st.columns(2)
        if r1.button("ルールを保存", key="ex_rules_save"):
            clean = []
            for r in edited_rules.to_dict("records"):
                kw = str(r.get("キーワード") or "").strip()
                if kw:
                    clean.append({"キーワード": kw, "処理": r.get("処理") or "経費",
                                  "科目": r.get("科目") or "", "店舗": r.get("店舗") or ""})
            st.session_state.expense_rules = clean
            save_state()
            st.session_state._card_msg = True
            st.session_state._card_msg_text = f"ルールを {len(clean)} 件保存しました（次の取り込みから使われます）。"
            st.rerun()
        if r2.button("保存済みのルールを、取り込み済みの明細にも当てはめる", key="ex_rules_apply",
                     disabled=exp.empty or not st.session_state.expense_rules,
                     help="キーワードに当てはまる明細の科目・店舗・経費/除外を、ルールどおりに上書きします"):
            recs = [ce.apply_rules(r, st.session_state.expense_rules) for r in exp.to_dict("records")]
            new_exp = pd.DataFrame(recs, columns=exp.columns)
            n = int((new_exp[["経費", "科目", "店舗"]].astype(str) != exp[["経費", "科目", "店舗"]].astype(str)).any(axis=1).sum())
            st.session_state.expense_data = new_exp
            save_state()
            st.session_state._card_msg = True
            st.session_state._card_msg_text = f"ルールを当てはめて {n} 件を更新しました。"
            st.rerun()


# ════════════════════════════════════════════════════════════════════════════
# 🛠 利用者管理（管理者のみ）
# ════════════════════════════════════════════════════════════════════════════
elif page == "🛠 利用者管理" and is_admin():
    render_admin()
