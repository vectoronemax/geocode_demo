#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
坐标系转换核心库：WGS84 ⇄ GCJ-02 ⇄ BD-09（离线，零第三方依赖，只用 math）

============================ 一、这三个坐标系是谁在用 ============================

WGS84（EPSG:4326，"真坐标"）
    世界大地测量系统 1984，GPS/北斗/伽利略等 GNSS 芯片直接输出的就是它。
    谁在用：手机/车机原始定位、OpenStreetMap、Google Earth 影像、Landsat/Sentinel
            遥感数据、GPS 轨迹（GPX）、绝大多数国际数据集、以及国内的**天地图**
            （严格说是 CGCS2000，与 WGS84 差在厘米级，做城市尺度分析可视为同一个）。
    特点：全球统一、有公开定义、可用 pyproj 严密转换到任何投影。

GCJ-02（国测局 02 坐标，俗称"火星坐标"）
    国家测绘部门制定的**公开地图保密处理**坐标。依据《测绘法》与地图审核制度，
    在中国境内公开发布的地图必须做保密处理，GCJ-02 就是这层处理的产物。
    谁在用：高德地图（含高德 POI/路径规划 API）、腾讯地图、Google Maps 中国区、
            阿里云地图服务、以及绝大多数国内地图 SDK 返回的坐标。
    特点：**不是基准变换，是人为加密**。偏移量随经纬度非线性变化，官方从未公布算法，
          流传的实现是逆向工程出来的近似式（本文件用的就是这一版），公开算法与官方
          真值一般在 1～2 m 量级差异 —— 对城市分析够用，对厘米级测绘不适用。

BD-09（百度坐标）
    百度在 GCJ-02 之上**再叠一层**自家偏移。BD-09 = GCJ-02 → 极坐标扰动 → 平移。
    谁在用：百度地图、百度地图开放平台 API、以及一切从百度抓来的 POI/边界数据。
    注意：BD-09 有经纬度版（bd09ll）和墨卡托版（bd09mc），本文件处理的是经纬度版。

一句话记法：**WGS84 是真的，GCJ-02 偏了一次，BD-09 偏了两次。**

============================ 二、为什么会差几百米 ============================

差异**不是**投影误差、不是椭球基准差、不是精度问题，是**故意加的偏移**：

  WGS84 → GCJ-02   算出一个随位置变化的 (Δ经度, Δ纬度)，在中国境内约 300～800 m，
                   方向也随地点变化（不是统一往东北推）。跑 --selftest 会打出实测值。
  GCJ-02 → BD-09   再加 (+0.0065°, +0.006°) 的常量平移，外加一个极坐标里的正弦扰动。
                   0.006° 纬度 ≈ 667 m，所以这一层本身就有 800～900 m 量级。

所以：**一份百度 POI 直接当 WGS84 用，能错出 1 公里以上**。这个量级足以让点位跨过
一整个街区、落进隔壁地块、掉到河对岸 —— 而地图上看起来"还在那一带"，非常容易漏掉。

它坑在哪（这才是实操里真正要命的）：
  1. 偏移量随位置变化，所以**没法用一个常数改回来**，也没法靠"整体平移"对齐。
  2. 逆变换（GCJ-02 → WGS84）官方无定义。常见的"减去偏移量"做法有 1～2 m 残差；
     本文件默认用不动点迭代求精确解，残差 < 1e-9°（亚毫米），见 gcj02_to_wgs84。
  3. **中国境外 GCJ-02 == WGS84**（out_of_china 直接返回原值）。所以境外点"转换"
     没有任何效果，这不是 bug —— 但如果你的数据里混了境外点，要知道它没被处理。
  4. **转两次 = 错两次**。已经是 GCJ-02 的高德 POI 再跑一次 wgs84_to_gcj02，
     会再偏 500 m。而且**从单个坐标值无法判断它是哪个坐标系**，只能靠数据来源
     元数据（哪个 API 给的）来确认。这是本项目里最容易翻车的一步，没有任何
     自动校验能救你 —— 只能在采集时把来源记清楚。

============================ 三、本文件实现的算法 ============================

用的是公开流传的标准实现（eviltransform / coordtransform 一脉），纯数学，**不联网**、
不调任何第三方 API。核心常量：

  a  = 6378245.0            克拉索夫斯基 1940 椭球长半轴（米）
  ee = 0.00669342162296594  该椭球第一偏心率平方（对应扁率 1/298.3）

  注：GCJ-02 名义上基于 CGCS2000，但流传的加密式在把角度偏移换算成度时用的是
      克拉索夫斯基椭球参数。这是算法本身的历史遗留，照抄即可，不要"修正"成 WGS84
      椭球参数 —— 改了就和高德/腾讯的实际坐标对不上了。

依赖：只有标准库 math。可直接 import，也可当命令行用：

    python3 scripts/coord_transform.py --selftest
    python3 scripts/coord_transform.py --point 116.397128 39.908722 --from wgs84 --to gcj02
    python3 scripts/coord_transform.py --point 116.404 39.915 --from gcj02 --to all
"""

from __future__ import annotations

import argparse
import math
import sys
from typing import Iterable, NamedTuple

# ---------------------------------------------------------------- 常量

PI = 3.1415926535897932384626
X_PI = PI * 3000.0 / 180.0          # BD-09 扰动用的角频率
A = 6378245.0                       # 克拉索夫斯基椭球长半轴（米）
EE = 0.00669342162296594323         # 该椭球第一偏心率平方

# GCJ-02 加密的生效范围（业界通用粗框，非官方边界）。
# 注意这是个**矩形框**，把周边国家和海域也框进来了；它只用来决定"要不要加偏移"，
# 不能当"是不是中国境内"用。港澳台在框内，且同样施加 GCJ-02 偏移。
CHINA_BBOX = (73.66, 3.86, 135.05, 53.55)   # (lon_min, lat_min, lon_max, lat_max)

CRS_NAMES = ("wgs84", "gcj02", "bd09")

# 校验用阈值
_PRECISION_MIN_DECIMALS = 4         # 小数点后 4 位 ≈ 11 m；少于这个数说明精度不够做点位分析
_NEAR_ZERO = 1e-9


# ---------------------------------------------------------------- 加密核心

def _transform_lat(x: float, y: float) -> float:
    """GCJ-02 纬度偏移多项式。x = lon - 105, y = lat - 35。返回值单位是"角度分量"，
    还要经过椭球换算才是度。这组魔数没有物理含义，是加密式的一部分，勿改。"""
    ret = (-100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y
           + 0.1 * x * y + 0.2 * math.sqrt(abs(x)))
    ret += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * PI) + 40.0 * math.sin(y / 3.0 * PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * PI) + 320.0 * math.sin(y * PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    """GCJ-02 经度偏移多项式。参数含义同 _transform_lat。"""
    ret = (300.0 + x + 2.0 * y + 0.1 * x * x
           + 0.1 * x * y + 0.1 * math.sqrt(abs(x)))
    ret += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * PI) + 40.0 * math.sin(x / 3.0 * PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * PI) + 300.0 * math.sin(x / 30.0 * PI)) * 2.0 / 3.0
    return ret


def out_of_china(lon: float, lat: float) -> bool:
    """点是否落在 GCJ-02 加密框之外。框外 GCJ-02 与 WGS84 相同，不做任何偏移。"""
    lon_min, lat_min, lon_max, lat_max = CHINA_BBOX
    return not (lon_min < lon < lon_max and lat_min < lat < lat_max)


# ---------------------------------------------------------------- 六个转换方向

def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """WGS84 → GCJ-02（加密方向，有解析式）。境外原样返回。"""
    if out_of_china(lon, lat):
        return lon, lat
    d_lat = _transform_lat(lon - 105.0, lat - 35.0)
    d_lon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * PI
    magic = 1 - EE * math.sin(rad_lat) ** 2
    sqrt_magic = math.sqrt(magic)
    # 把"角度分量"按当地子午圈/卯酉圈曲率半径换算成经纬度增量
    d_lat = (d_lat * 180.0) / ((A * (1 - EE)) / (magic * sqrt_magic) * PI)
    d_lon = (d_lon * 180.0) / (A / sqrt_magic * math.cos(rad_lat) * PI)
    return lon + d_lon, lat + d_lat


def gcj02_to_wgs84(lon: float, lat: float, *, exact: bool = True) -> tuple[float, float]:
    """GCJ-02 → WGS84（解密方向，**无解析式**，只能求数值解）。

    exact=True （默认）不动点迭代：反复用 wgs84_to_gcj02 试算并修正残差。
                偏移函数足够平滑、雅可比接近单位阵，一般 3～4 轮收敛到 < 1e-9°
                （亚毫米），且不会发散。
    exact=False 常见的"减去正向偏移量"近似（lon*2 - fwd_lon）。快一点，
                残差 1～2 m。做百万级点位、且下游容忍米级误差时可以用。

    境外原样返回。
    """
    if out_of_china(lon, lat):
        return lon, lat
    if not exact:
        fwd_lon, fwd_lat = wgs84_to_gcj02(lon, lat)
        return lon * 2 - fwd_lon, lat * 2 - fwd_lat

    w_lon, w_lat = lon, lat
    for _ in range(30):
        t_lon, t_lat = wgs84_to_gcj02(w_lon, w_lat)
        d_lon, d_lat = lon - t_lon, lat - t_lat
        w_lon += d_lon
        w_lat += d_lat
        if abs(d_lon) < 1e-11 and abs(d_lat) < 1e-11:
            break
    return w_lon, w_lat


def gcj02_to_bd09(lon: float, lat: float) -> tuple[float, float]:
    """GCJ-02 → BD-09。在极坐标下加正弦扰动，再平移 (+0.0065°, +0.006°)。
    注意这一层**全球生效**，不看是否在中国境内 —— 百度就是这么定义的。"""
    z = math.sqrt(lon * lon + lat * lat) + 0.00002 * math.sin(lat * X_PI)
    theta = math.atan2(lat, lon) + 0.000003 * math.cos(lon * X_PI)
    return z * math.cos(theta) + 0.0065, z * math.sin(theta) + 0.006


def bd09_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    """BD-09 → GCJ-02。

    这是百度公布的标准逆式，但它和 gcj02_to_bd09 **不是严格互逆**：正向的扰动项
    用 GCJ 纬度、逆向用 (BD 纬度 − 0.006)，两者差一点点，往返实测残差 5～10 cm
    （见 --selftest ②）。这是百度算法自身的定义缺陷，不是本实现的 bug。

    也可以改用不动点迭代求"真逆"，往返残差能压到 1e-9 m —— 但那样算出来的
    GCJ 坐标会和其它所有工具（百度自家转换器、各语言的 coordtransform 库）
    差 5～10 cm。这里选择**与生态一致**：10 cm 远小于 GPS 自身精度，
    更远小于本文件要解决的几百米量级问题，不值得为它牺牲互操作性。
    """
    x = lon - 0.0065
    y = lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * X_PI)
    return z * math.cos(theta), z * math.sin(theta)


def wgs84_to_bd09(lon: float, lat: float) -> tuple[float, float]:
    return gcj02_to_bd09(*wgs84_to_gcj02(lon, lat))


def bd09_to_wgs84(lon: float, lat: float, *, exact: bool = True) -> tuple[float, float]:
    return gcj02_to_wgs84(*bd09_to_gcj02(lon, lat), exact=exact)


_DISPATCH = {
    ("wgs84", "gcj02"): wgs84_to_gcj02,
    ("wgs84", "bd09"): wgs84_to_bd09,
    ("gcj02", "wgs84"): gcj02_to_wgs84,
    ("gcj02", "bd09"): gcj02_to_bd09,
    ("bd09", "wgs84"): bd09_to_wgs84,
    ("bd09", "gcj02"): bd09_to_gcj02,
}


def convert(lon: float, lat: float, src: str, dst: str) -> tuple[float, float]:
    """统一入口。src/dst ∈ {wgs84, gcj02, bd09}，大小写与连字符不敏感。"""
    src = src.lower().replace("-", "").replace("_", "")
    dst = dst.lower().replace("-", "").replace("_", "")
    if src not in CRS_NAMES or dst not in CRS_NAMES:
        raise ValueError(f"坐标系只能是 {CRS_NAMES}，收到 src={src!r} dst={dst!r}")
    if src == dst:
        return lon, lat
    return _DISPATCH[(src, dst)](lon, lat)


# ---------------------------------------------------------------- 距离

def haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """球面大圆距离（米）。用来量"这次转换把点挪了多远"，几百米量级足够准。"""
    r = 6371008.8                     # WGS84 平均半径
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


# ---------------------------------------------------------------- 坐标校验

class Issue(NamedTuple):
    """一条校验发现。level ∈ {ERROR, WARN, INFO}。

    ERROR 这个点不能用，转换结果无意义，必须回去修数据。
    WARN  能转，但结论要打折 / 需要人确认。
    INFO  提个醒，不影响使用。
    """
    level: str
    code: str
    message: str


def _in_china_bbox(lon: float, lat: float) -> bool:
    lon_min, lat_min, lon_max, lat_max = CHINA_BBOX
    return lon_min <= lon <= lon_max and lat_min <= lat <= lat_max


def _decimals(raw: object) -> int:
    """数出小数位数，用于判断精度。拿不准就返回一个大数（视为精度足够）。"""
    s = str(raw).strip().lower()
    if "e" in s:                      # 科学计数法，按足够精度处理
        return 99
    return len(s.split(".", 1)[1]) if "." in s else 0


def validate_point(lon: object, lat: object) -> tuple[float | None, float | None, list[Issue]]:
    """对一个"声称是 (经度, 纬度)"的输入做体检。

    返回 (lon, lat, issues)。解析失败时前两项为 None。
    注意参数顺序是 **(经度, 纬度)** = (x, y) = (lon, lat)，
    和 GIS/GeoJSON 一致，和很多人口头说的"经纬度"一致，
    但和 Google 搜索框里的 "39.9,116.4"（纬度在前）相反 —— 这正是写反的根源。

    查这几类：
      ① 解析不出数字      ERROR  空值、中文、度分秒字符串、Excel 存成文本的脏数据
      ② 超出全球合法范围  ERROR  |纬度|>90 或 |经度|>180
      ③ 经纬度写反        ERROR/WARN  纬度 >90 基本可判死；两者都合法时用"换过来
                                      正好落在中国"来判，给建议不给结论
      ④ (0, 0)            ERROR  几内亚湾"零号岛"，是缺失值哨兵的典型伪装
      ⑤ 落在加密框外      WARN   GCJ-02 不生效，转换是恒等变换，不是没转成功
      ⑥ 小数位太少        INFO   4 位 ≈ 11 m；只有 1～2 位的坐标做不了点位分析
    """
    issues: list[Issue] = []

    def _num(v: object, who: str) -> float | None:
        if v is None:
            issues.append(Issue("ERROR", "NOT_NUMBER", f"{who}为空"))
            return None
        s = str(v).strip()
        if s == "" or s.lower() in ("nan", "none", "null", "na", "-"):
            issues.append(Issue("ERROR", "NOT_NUMBER", f"{who}为空"))
            return None
        try:
            return float(s)
        except ValueError:
            issues.append(Issue("ERROR", "NOT_NUMBER", f"{who}不是数字：{s!r}"))
            return None

    x = _num(lon, "经度")
    y = _num(lat, "纬度")
    if x is None or y is None:
        return x, y, issues

    # ② 全球范围
    lat_bad = abs(y) > 90
    lon_bad = abs(x) > 180
    if lat_bad:
        issues.append(Issue("ERROR", "LAT_OUT_OF_RANGE", f"纬度 {y} 超出 [-90, 90]"))
    if lon_bad:
        issues.append(Issue("ERROR", "LON_OUT_OF_RANGE", f"经度 {x} 超出 [-180, 180]"))

    # ③ 写反
    swap_ok = abs(x) <= 90 and abs(y) <= 180
    if lat_bad and swap_ok:
        issues.append(Issue(
            "ERROR", "SWAPPED",
            f"经纬度写反了：纬度不可能是 {y}。对调后 经度={y}, 纬度={x} 是合法坐标"
            + ("，且落在中国境内" if _in_china_bbox(y, x) else "")))
    elif (not lat_bad and not lon_bad
          and not _in_china_bbox(x, y) and _in_china_bbox(y, x)):
        issues.append(Issue(
            "WARN", "SWAPPED",
            f"疑似经纬度写反：按 (经度={x}, 纬度={y}) 落在中国境外，"
            f"对调成 (经度={y}, 纬度={x}) 正好落在中国境内"))

    # ④ 零号岛
    if abs(x) < _NEAR_ZERO and abs(y) < _NEAR_ZERO:
        issues.append(Issue("ERROR", "NULL_ISLAND",
                            "(0, 0) 在几内亚湾外海，几乎一定是缺失值被填成了 0"))

    # ⑤ 加密框外
    if not lat_bad and not lon_bad and out_of_china(x, y):
        issues.append(Issue("WARN", "OUT_OF_CHINA",
                            "落在 GCJ-02 加密范围外，三个坐标系在此重合，转换不产生偏移"))

    # ⑥ 精度
    d = min(_decimals(lon), _decimals(lat))
    if d < _PRECISION_MIN_DECIMALS:
        # 1° 纬度 ≈ 111 km，所以第 d 位小数对应 111000 / 10^d 米
        m = 111_000 / 10 ** d
        size = f"{m / 1000:.0f} km" if m >= 1000 else f"{m:.0f} m"
        issues.append(Issue("INFO", "LOW_PRECISION",
                            f"小数位只有 {d} 位（≈{size} 网格），"
                            f"点位精度不足，建议至少 {_PRECISION_MIN_DECIMALS} 位（≈11 m）"))

    return x, y, issues


def worst_level(issues: Iterable[Issue]) -> str:
    """一组 issue 里最严重的等级。没有 issue 返回 OK。"""
    levels = {i.level for i in issues}
    for lv in ("ERROR", "WARN", "INFO"):
        if lv in levels:
            return lv
    return "OK"


# ---------------------------------------------------------------- 自检

# 10 个真实地标的 WGS84 坐标，用于展示偏移量级（也是 --selftest 的往返测试样本）
ANCHORS = [
    ("天安门", 116.397128, 39.908722),
    ("上海外滩", 121.490317, 31.236305),
    ("广州塔", 113.324520, 23.106414),
    ("成都天府广场", 104.065751, 30.657457),
    ("西安钟楼", 108.945227, 34.263161),
    ("深圳市民中心", 114.058921, 22.546248),
    ("杭州西湖", 120.148429, 30.236764),
    ("武汉黄鹤楼", 114.302976, 30.543141),
    ("南京新街口", 118.789423, 32.041546),
    ("重庆解放碑", 106.577023, 29.559416),
    ("乌鲁木齐", 87.617729, 43.792818),
    ("哈尔滨", 126.534967, 45.803775),
    ("三亚", 109.508268, 18.247872),
    ("拉萨布达拉宫", 91.117212, 29.657900),
    ("香港中环", 114.158100, 22.281600),
]


def selftest() -> int:
    """跑三组检查：往返精度、偏移量级、境外恒等。返回退出码。

    两条阈值不同，因为两条链路的性质不同：
      GCJ ⇄ WGS84  逆变换是我们自己迭代求的**真逆**，所以要求亚微米级
      GCJ ⇄ BD-09  用百度公布的正/逆式，二者天生不严格互逆，残差 ~0.1 m 是
                   算法自带的，只要不劣化就算通过（见 bd09_to_gcj02 文档）
    """
    ok = True
    tol_wgs, tol_bd = 1e-6, 0.5     # 米
    print("=" * 78)
    print("① 往返精度：X → Y → X 应该回到原点")
    print("-" * 78)
    print(f"{'地点':<14}{'W→G→W (m)':>14}{'W→B→W (m)':>14}{'G→B→G (m)':>14}")
    worst_wgs = worst_bd = 0.0
    for name, lon, lat in ANCHORS:
        g = wgs84_to_gcj02(lon, lat)
        b = wgs84_to_bd09(lon, lat)
        e1 = haversine_m(lon, lat, *gcj02_to_wgs84(*g))
        e2 = haversine_m(lon, lat, *bd09_to_wgs84(*b))
        e3 = haversine_m(*g, *bd09_to_gcj02(*gcj02_to_bd09(*g)))
        worst_wgs = max(worst_wgs, e1)
        worst_bd = max(worst_bd, e2, e3)
        print(f"{name:<14}{e1:>14.3e}{e2:>14.3e}{e3:>14.3e}")
    for label, val, tol, note in (
            ("GCJ⇄WGS84 往返", worst_wgs, tol_wgs, "迭代真逆，应≈0"),
            ("含 BD-09 往返 ", worst_bd, tol_bd, "百度正逆式非严格互逆，~0.1 m 属正常")):
        good = val < tol
        ok = ok and good
        print(f"\n{label}最大误差 {val:.3e} m  阈值 {tol:g} m  "
              f"{'✓ 通过' if good else '✗ 不通过'}  （{note}）")

    print()
    print("② 偏移量级：同一个点在三个坐标系里差多远")
    print("-" * 78)
    print(f"{'地点':<14}{'W→G (m)':>12}{'G→B (m)':>12}{'W→B (m)':>12}"
          f"{'Δ经度(°)':>12}{'Δ纬度(°)':>12}")
    wg_all = []
    for name, lon, lat in ANCHORS:
        g = wgs84_to_gcj02(lon, lat)
        b = gcj02_to_bd09(*g)
        d_wg = haversine_m(lon, lat, *g)
        d_gb = haversine_m(*g, *b)
        d_wb = haversine_m(lon, lat, *b)
        if d_wg > 1:
            wg_all.append(d_wg)
        print(f"{name:<14}{d_wg:>12.1f}{d_gb:>12.1f}{d_wb:>12.1f}"
              f"{g[0] - lon:>12.6f}{g[1] - lat:>12.6f}")
    print(f"\n境内 W→G 偏移范围 {min(wg_all):.0f} ~ {max(wg_all):.0f} m"
          f"（{len(wg_all)} 个点，均值 {sum(wg_all) / len(wg_all):.0f} m）")

    print()
    print("③ 境外恒等：加密框外三系应完全重合")
    print("-" * 78)
    for name, lon, lat in [("巴黎", 2.352222, 48.856614),
                           ("东京", 139.767052, 35.681167),
                           ("纽约", -74.005974, 40.712776)]:
        g = wgs84_to_gcj02(lon, lat)
        d = haversine_m(lon, lat, *g)
        flag = "✓" if d == 0 else "✗"
        print(f"{name:<10} W→G 偏移 {d:.6f} m  {flag}")
        if d != 0:
            ok = False
    print(f"\n加密框 = 经度 [{CHINA_BBOX[0]}, {CHINA_BBOX[2]}]，"
          f"纬度 [{CHINA_BBOX[1]}, {CHINA_BBOX[3]}]（业界通用粗框，非官方边界）")

    print()
    print("=" * 78)
    print("自检通过 ✓" if ok else "自检未通过 ✗")
    return 0 if ok else 1


# ---------------------------------------------------------------- 命令行

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="WGS84 / GCJ-02 / BD-09 坐标互转（离线）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("============================ 三")[0])
    ap.add_argument("--point", nargs=2, metavar=("LON", "LAT"),
                    help="单点转换，注意顺序是 经度 纬度")
    ap.add_argument("--from", dest="src", default="wgs84", choices=CRS_NAMES,
                    help="源坐标系（默认 wgs84）")
    ap.add_argument("--to", dest="dst", default="all",
                    choices=[*CRS_NAMES, "all"], help="目标坐标系（默认 all）")
    ap.add_argument("--selftest", action="store_true", help="跑算法自检并打印偏移量级")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if not args.point:
        ap.print_help()
        return 2

    lon, lat, issues = validate_point(args.point[0], args.point[1])
    for it in issues:
        print(f"[{it.level:<5}] {it.code:<18} {it.message}", file=sys.stderr)
    if lon is None or lat is None or worst_level(issues) == "ERROR":
        print("\n存在 ERROR，已停止转换。", file=sys.stderr)
        return 1

    targets = list(CRS_NAMES) if args.dst == "all" else [args.dst]
    print(f"\n源坐标系 {args.src}：经度 {lon}, 纬度 {lat}")
    for dst in targets:
        o_lon, o_lat = convert(lon, lat, args.src, dst)
        d = haversine_m(lon, lat, o_lon, o_lat)
        mark = "（同一坐标系）" if dst == args.src else f"位移 {d:8.1f} m"
        print(f"  → {dst:<6} 经度 {o_lon:.6f}, 纬度 {o_lat:.6f}    {mark}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
