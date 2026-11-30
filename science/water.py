# agribot - 自主農務監控 Telegram bot
# Copyright (C) 2026 Hou-ming Huang
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

# ======================================================================
# 作物需水 — 純計算核心 (Science: Crop Water Demand, ETc)
# ======================================================================
# 把「全大氣通用」的參考蒸散量 ET₀ 轉成「這個作物、這個生長階段」的實際需水 ETc：
#     ETc = ET₀ × Kc
# 其中作物係數 Kc 隨生長階段變化（幼苗低、滿冠高、成熟回落），而「現在是哪個階段」
# 由 GDD 進度（accumulated / target）推得——這正是 GDD 與 ET₀ 的橋樑。
#
# 誠實原則：Kc 為逐作物的近似值、ET₀ 本身已標數據成色，兩個近似相乘不確定性會疊加，
# 故 ETc 一律當「有依據的參考」而非精確量測，土壤濕度實測仍是最終裁判。
# 本模組為純函數：GDD 進度與 ET₀ 由呼叫端傳入，不讀 state/DB。

# FAO-56 四階段 Kc 曲線的簡化版：以「成熟進度百分比」(GDD累計/目標) 切四段。
# 數值為各作物常見範圍的代表值；嗜熱速生葉菜（空心菜）滿冠 Kc 偏高、葉菜類略低。
# 階段門檻 (frac_lo, frac_hi]：初期→發育→中期(滿冠)→後期(成熟/衰老)。
_STAGE_BOUNDS = (0.20, 0.55, 0.85)  # <20% 初期；20~55% 發育；55~85% 中期；>85% 後期

# 各作物四階段 Kc：(初期, 中期滿冠, 後期)。發育期在初期與中期間線性內插。
# 查不到的作物用 DEFAULT（比對規則見 lookup_kc）。
_CROP_KC = {
    "空心菜 (Water Spinach)": (0.50, 1.15, 1.00),
    "萵苣 (Lettuce)":         (0.45, 1.00, 0.95),
    "高麗菜 (Cabbage)":       (0.45, 1.05, 0.95),
    "小白菜":                 (0.45, 1.00, 0.90),
    "番茄 (Tomato)":          (0.50, 1.15, 0.80),
    "小黃瓜 (Cucumber)":      (0.50, 1.10, 0.80),
    "草莓 (Strawberry)":      (0.45, 1.00, 0.80),
    "馬鈴薯 (Potato)":        (0.45, 1.10, 0.75),
    "玉米 (Corn)":            (0.40, 1.15, 0.70),
    "水稻 (Rice)":            (1.05, 1.20, 0.90),  # 水稻特殊：全程偏高
    # 2026-12-01 補：秋冬葉菜與根莖菜。中期／後期取自 FAO-56 表 12（小型蔬菜、十字花科），
    # 表上沒有的作物借同類的值並註明；初期沿用本表葉菜的 0.45（幼苗葉面小、畦面常有覆蓋）。
    "白蘿蔔":                 (0.45, 0.90, 0.85),  # FAO Radish
    "菠菜":                   (0.45, 1.00, 0.95),  # FAO Spinach
    "蔥":                     (0.45, 1.00, 1.00),  # FAO Onion (green)：採收前不落葉，後期不回落
    "洋蔥":                   (0.45, 1.05, 0.75),  # FAO Onion (dry)：與青蔥分開，後期倒伏乾燥
    "青花筍":                 (0.45, 1.05, 0.95),  # FAO Broccoli（青花筍為青花菜與芥藍的雜交種）
    "青花菜":                 (0.45, 1.05, 0.95),  # FAO Broccoli
    "大頭菜":                 (0.45, 1.05, 0.95),  # 結頭菜，FAO 無專屬值，借十字花科（Cabbage 類）
    "雞腿芥蘭":               (0.45, 1.05, 0.95),  # FAO 無專屬值，借十字花科
    "芥藍":                   (0.45, 1.05, 0.95),  # 同上
    "A菜":                    (0.45, 1.00, 0.95),  # 葉萵苣，同 FAO Lettuce
    "大葉茼蒿":               (0.45, 1.00, 0.95),  # FAO 無專屬值，借葉菜（Lettuce 類）
    "茼蒿":                   (0.45, 1.00, 0.95),  # 同上
}
_DEFAULT_KC = (0.45, 1.05, 0.85)


def lookup_kc(crop_name: str):
    """
    查作物的 (初期, 中期, 後期) Kc，回傳 (Kc 三元組, 是否命中)。
    先精確比對；再看表中哪個作物的中文名出現在使用者取的名字裡（「水果玉米」→玉米、
    「青蔥」→蔥），同時命中多個時取名字最長者（「洋蔥」不會被「蔥」搶走）。都沒有才用預設。
    """
    if crop_name in _CROP_KC:
        return _CROP_KC[crop_name], True
    name = str(crop_name or "")
    hits = [k for k in _CROP_KC if k.split()[0] in name]
    if hits:
        return _CROP_KC[max(hits, key=lambda k: len(k.split()[0]))], True
    return _DEFAULT_KC, False


def growth_stage(frac: float) -> str:
    """由成熟進度比例 frac (accumulated_gdd / target_gdd) 判定生長階段中文標籤。"""
    lo, mid, hi = _STAGE_BOUNDS
    if frac < lo:
        return "初期（幼苗）"
    if frac < mid:
        return "發育期（旺盛生長）"
    if frac < hi:
        return "中期（滿冠）"
    return "後期（成熟/採收）"


def crop_kc(crop_name: str, frac: float) -> float:
    """
    依作物與成熟進度比例回傳作物係數 Kc。
    初期/中期/後期取固定值，發育期在初期↔中期間線性內插（避免階段邊界跳變）。
    """
    (kc_ini, kc_mid, kc_end), _ = lookup_kc(crop_name)
    lo, mid, hi = _STAGE_BOUNDS
    if frac < lo:
        return kc_ini
    if frac < mid:  # 發育期：kc_ini → kc_mid 線性爬升
        return round(kc_ini + (kc_mid - kc_ini) * (frac - lo) / (mid - lo), 2)
    if frac < hi:
        return kc_mid
    # 後期：kc_mid → kc_end 線性回落（frac 夾在 [hi, 1.2] 內，>1.2 視為已達 kc_end）
    span = min(max(frac, hi), 1.2)
    return round(kc_mid + (kc_end - kc_mid) * (span - hi) / (1.2 - hi), 2)


def crop_water_demand(crop_name: str, accumulated_gdd: float, target_gdd: float, et0_mm):
    """
    計算單一作物今日的作物需水 ETc = ET₀ × Kc。
    回傳 dict：stage / kc / etc / frac。et0_mm 為 None（無法取得 ET₀）時 etc 也為 None。
    """
    try:
        frac = float(accumulated_gdd) / float(target_gdd) if target_gdd else 0.0
    except (TypeError, ValueError, ZeroDivisionError):
        frac = 0.0
    frac = max(0.0, frac)
    kc = crop_kc(crop_name, frac)
    etc = None
    if et0_mm is not None:
        try:
            etc = round(float(et0_mm) * kc, 2)
        except (TypeError, ValueError):
            etc = None
    return {"stage": growth_stage(frac), "kc": kc, "etc": etc, "frac": round(frac, 3)}


# ======================================================================
# 土壤乾燥速度 — 把「蒸散幾公釐」接到「含水率掉幾 %」
# ======================================================================
# 理論換算：含水率是體積比，根區深度 D mm 的土層每失去 1 mm 的水，含水率下降 100/D 個百分點。
# 實測校正：理論值不知道探針埋多深、土壤排水多快，所以另外拿「無雨也沒澆水的日子」
# 實際掉了幾 % 去除以當天的 ET₀，得到「每 1 mm ET₀ 對應含水率下降幾 %」的經驗係數。
# 這個係數把 Kc、根區深度、土質一起吸收進去，樣本夠多時比理論值可信。
DRYDOWN_MIN_SAMPLES = 3     # 少於此數不做實測校正，只給理論值
DRYDOWN_MIN_ET0_MM = 0.5    # ET₀ 太小的日子（陰雨冷天）比值不穩定，不納入


def mm_per_pct(root_depth_mm: float) -> float:
    """把根區含水率拉高（或降低）1 個百分點所對應的水量（mm；1 mm ＝ 每平方公尺 1 公升）。"""
    return round(root_depth_mm / 100.0, 2)


def theoretical_drydown_pct(etc_mm, root_depth_mm: float):
    """理論乾燥速度（含水率每日下降幾個百分點）＝ ETc ÷ 根區深度 × 100。輸入缺值回 None。"""
    if etc_mm is None or not root_depth_mm or root_depth_mm <= 0:
        return None
    return round(float(etc_mm) / float(root_depth_mm) * 100.0, 2)


def drydown_coefficient(samples):
    """
    由 [(et0_mm, 實測含水率日降幅_pct), ...] 求經驗係數（每 1 mm ET₀ 掉幾 %），取中位數抗離群。
    只收 ET₀ ≥ DRYDOWN_MIN_ET0_MM 且降幅為正的樣本（降幅 ≤ 0 代表有澆水或下雨）。
    有效樣本少於 DRYDOWN_MIN_SAMPLES 時回 None。回傳 {"k": 係數, "n": 樣本數}。
    """
    ratios = []
    for et0, drop in samples or []:
        try:
            et0, drop = float(et0), float(drop)
        except (TypeError, ValueError):
            continue
        if et0 >= DRYDOWN_MIN_ET0_MM and drop > 0:
            ratios.append(drop / et0)
    if len(ratios) < DRYDOWN_MIN_SAMPLES:
        return None
    ratios.sort()
    mid = len(ratios) // 2
    k = ratios[mid] if len(ratios) % 2 else (ratios[mid - 1] + ratios[mid]) / 2.0
    return {"k": round(k, 3), "n": len(ratios)}


def days_until_dry(theta_now, dry_threshold, rate_pct_per_day):
    """
    照目前乾燥速度、且期間不下雨不澆水，幾天後含水率跌破乾燥警戒。
    已低於警戒回 0.0；速度不明或非正值回 None。
    """
    try:
        theta_now, dry_threshold = float(theta_now), float(dry_threshold)
    except (TypeError, ValueError):
        return None
    if theta_now <= dry_threshold:
        return 0.0
    if rate_pct_per_day is None or rate_pct_per_day <= 0:
        return None
    return round((theta_now - dry_threshold) / rate_pct_per_day, 1)
