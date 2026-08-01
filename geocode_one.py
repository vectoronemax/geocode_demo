"""高德地理编码 · 单地址最小版。

输入一个中文地址，输出经纬度 + 全部返回字段。

    python geocode_one.py
    python geocode_one.py "上海市黄浦区南京东路"
    python geocode_one.py "南京东路" --city 上海

============================
这个"最小版"为什么不是三行
============================

三行版本长这样，网上到处都是：

    r = requests.get(URL, params={"key": KEY, "address": addr}).json()
    lng, lat = r["geocodes"][0]["location"].split(",")
    print(lng, lat)

它在四个地方会**静悄悄地给出错误答案**——不报错，不抛异常，
就是给你一个错的坐标，你还拿去画了图：

    1. 高德把所有失败都塞在 HTTP 200 里。Key 错了是 200，配额烧完了也是 200。
       区别只在 body 的 infocode。上面这行会在 `geocodes[0]` 处抛 IndexError，
       而学员看到 IndexError 只会以为"这个地址查不到"。

    2. location 是「经度,纬度」，经度在前。folium 要的是 [lat, lon]，
       顺序写反点会飞到南极圈外，而 matplotlib 照样给你画出来。

    3. **level 太粗 = 假成功**。查不到你要的地方时，高德不会报错，
       它给你一个市中心的点，status 照样是 1。上海所有匹配不上的地址
       会返回人民广场附近同一个点——图能画出来，图是错的。

    4. 返回的是 GCJ-02，不是 GPS 的 WGS-84。直接画在 OSM 底图上整体偏 300–600 米。

所以下面每一段都在处理其中一件事。真正发请求的代码仍然只有一行。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import requests

from coord_transform import gcj02_to_wgs84, haversine_m

# ---------------------------------------------------------------------------
# Key：只从环境变量读，源码里没有也不会有 Key 常量
# ---------------------------------------------------------------------------
#
# 这里**故意不提供** `AMAP_KEY = "..."` 这样的常量让人填。
# 理由：源码里留一个"把 Key 填这里"的空位，最后一定会有人填了真 Key
# 然后 git commit 推上去。GitHub 的密钥扫描能在几分钟内发现它，
# 高德那边则可能在你察觉之前就被刷掉配额。
#
# 三种正规取法，按场景选：
#     命令行  →  export AMAP_KEY=你的key
#     Web 应用 →  st.secrets（见 app.py 和 .streamlit/secrets.toml.example）
#     CI/部署  →  平台的环境变量 / Secrets 配置面板


def load_key() -> str:
    """从环境变量 AMAP_KEY 读。读不到就退出，不用空 Key 兜底。

    拿空 Key 去请求会收到一个含糊的 10001，学员会以为是 Key 申请错了，
    然后在控制台里白转半小时。不如现在就说清楚。
    """
    key = os.environ.get("AMAP_KEY", "").strip()
    if not key:
        sys.exit(
            "环境变量 AMAP_KEY 没有设置。\n\n"
            "  临时用（只在当前终端有效）：\n"
            "      export AMAP_KEY=你的key\n\n"
            "  Key 要在高德控制台申请，「服务平台」必须选 **Web服务**，\n"
            "  不是「Web端(JS API)」——两种 Key 长得一样但不通用：\n"
            "      https://console.amap.com/dev/key/app\n\n"
            "  （网页版请用 app.py，Key 走 st.secrets 或页面输入框）"
        )
    return key


def mask(key: str) -> str:
    """打码，避免课堂投屏 / 日志泄露真 Key。"""
    return key[:4] + "*" * max(0, len(key) - 8) + key[-4:] if len(key) > 8 else "****"


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------

URL_GEOCODE = "https://restapi.amap.com/v3/geocode/geo"

#: infocode 分档。完整的三档表在 ../poi_amap_demo/src/config.py，
#: 这里只列最常撞上的几个，够单地址演示用。
INFOCODE_MESSAGES: dict[str, str] = {
    "10000": "请求正常",
    "10001": "key 不正确或已过期",
    "10002": "没有权限使用该服务，或接口路径拼写错误",
    "10003": "已超出日访问量，次日 0:00 自动解封",
    "10004": "单位时间内访问过于频繁（QPS 超限），等一分钟再试",
    "10005": "IP 白名单不通过：当前机器 IP 不在控制台白名单里",
    "10009": "请求 key 与绑定平台不符",
    "20000": "请求参数非法",
    "20001": "缺少必填参数",
}

INFOCODE_HINTS: dict[str, str] = {
    "10009": (
        "八成是 Key 类型选错了。控制台创建 Key 时「服务平台」要选 **Web服务**，\n"
        "        不是「Web端(JS API)」。两种 Key 长得一样但不通用。"
    ),
    "10001": "先确认 Key 没有多余空格、没带引号、没换行，再去控制台确认它还没过期。",
    "10005": "你的 Key 配了 IP 白名单但当前 IP 不在里面。教学演示直接把白名单清空最省事。",
}


# ---------------------------------------------------------------------------
# level 判定：这是本文件最重要的一段
# ---------------------------------------------------------------------------
#
# status=1 只说明"接口调通了"，**不说明"找到你要的地方了"**。
# 找不到的时候高德会返回一个更粗粒度的点（市中心、区中心）充数，
# 这时 level 字段是唯一的线索。

#: 定位到具体点，可以直接用于点位分析。
LEVEL_PRECISE = frozenset({
    "门牌号", "单元号", "门址", "兴趣点", "住宅区", "道路交叉路口", "热点商圈",
})

#: 街道 / 乡镇级，几百米到几公里误差。做热力图勉强，做门店选址不行。
LEVEL_COARSE = frozenset({"道路", "村庄", "乡镇"})

#: 等于没匹配上——返回的是行政区中心点，不是你那个地址。
LEVEL_USELESS = frozenset({"国家", "省", "市", "区县", "开发区", "未知"})


def judge_level(level: str) -> tuple[str, str]:
    """把 level 翻译成"这个坐标能不能用"。

    Returns:
        (标记, 人话解释)
    """
    if level in LEVEL_PRECISE:
        return "OK", "精确匹配，可直接用于点位分析"
    if level in LEVEL_COARSE:
        return "WARN", "只到街道/乡镇级，误差几百米～几公里；做门牌级分析不够"
    if level in LEVEL_USELESS:
        return "ERROR", (
            "等于没匹配上！返回的是行政区中心点，不是这个地址的位置。\n"
            "                     批量处理时这类必须剔除，否则会有一堆点重叠在市中心。"
        )
    return "WARN", "未收录的 level 取值，建议人工确认"


# ---------------------------------------------------------------------------
# 请求
# ---------------------------------------------------------------------------


def geocode(address: str, key: str, city: str | None = None) -> dict[str, Any]:
    """调一次地理编码接口，返回解析好的 JSON。

    只做一件额外的事：**检查 infocode**。因为高德所有失败都是 HTTP 200，
    resp.raise_for_status() 通过 ≠ 请求成功。

    Args:
        address: 中文地址。
        key: 高德 Web服务 Key。
        city: 限定城市，强烈建议传。地址写不全时（"南京东路"、"中山路"）
            全国有大量重名，不限定城市高德会给你随便挑一个。

    Returns:
        高德返回的完整 JSON（dict）。

    Raises:
        SystemExit: infocode 不是 10000 时直接退出并打印排查建议。
    """
    params: dict[str, str] = {"key": key, "address": address, "output": "JSON"}
    if city:
        params["city"] = city

    resp = requests.get(URL_GEOCODE, params=params, timeout=10)

    # 这一行只能证明"服务器回话了"，不能证明"请求成功了"
    resp.raise_for_status()

    data = resp.json()

    infocode = data.get("infocode", "")
    if infocode != "10000":
        meaning = INFOCODE_MESSAGES.get(infocode, "未收录的错误码，请查官方状态码表")
        msg = (
            f"\n请求失败（注意 HTTP 状态码是 {resp.status_code}，高德把错误藏在 body 里）\n"
            f"  infocode = {infocode}\n"
            f"  info     = {data.get('info', '?')}\n"
            f"  含义     = {meaning}"
        )
        hint = INFOCODE_HINTS.get(infocode)
        if hint:
            msg += f"\n  提示     ： {hint}"
        sys.exit(msg)

    return data


# ---------------------------------------------------------------------------
# 打印
# ---------------------------------------------------------------------------


def fmt(value: Any) -> str:
    """格式化高德返回的字段值。

    有个小坑：高德用**空数组 `[]`** 表示"这个字段没有值"，
    不是 null 也不是空字符串。直接 print 会看到一串 `[]`，
    存进 CSV 会得到字面量 "[]"。所以统一转成 "(空)"。
    """
    if value is None or value == [] or value == "":
        return "(空)"
    if isinstance(value, dict):
        # neighborhood / building 是 {"name": [], "type": []} 这种结构
        inner = {k: v for k, v in value.items() if v not in ([], "", None)}
        return json.dumps(inner, ensure_ascii=False) if inner else "(空)"
    if isinstance(value, list):
        return "、".join(str(v) for v in value)
    return str(value)


def rule(title: str) -> None:
    print(f"\n── {title} " + "─" * max(0, 56 - len(title) * 2))


def report(address: str, city: str | None, key: str, data: dict[str, Any]) -> None:
    """把返回的全部字段打印出来。"""
    print("=" * 60)
    print(" 高德地理编码 · 单地址最小版")
    print("=" * 60)
    print(f"输入地址   : {address}")
    print(f"city 限定  : {city or '(未指定 —— 全国范围搜索，重名地址有风险)'}")
    print(f"使用的 Key : {mask(key)}")

    # ---- 1. 调用结果 ----
    rule("1. 调用结果")
    count = int(data.get("count", "0"))
    print(f"status   : {data.get('status')}   (1=成功，0=失败)")
    print(f"infocode : {data.get('infocode')}   ({INFOCODE_MESSAGES.get(data.get('infocode', ''), '?')})")
    print(f"count    : {count}   命中候选数")

    if count == 0:
        print("\n没有匹配结果。地址可能写得太简略、有错别字，或者根本不存在。")
        print("建议：补全省市区，或改用 city 参数限定范围。")
        return

    if count > 1:
        print(f"\n⚠️  一址多点：这个地址命中了 {count} 个候选。")
        print("    下面只展示第一个。批量处理时默认取第一个是有风险的，")
        print("    应该记录 count，并在候选点相距较远时转人工核对。")

    g = data["geocodes"][0]

    # ---- 2. 标准化地址与匹配级别 ----
    rule("2. 标准化地址与匹配级别")
    print(f"formatted_address : {fmt(g.get('formatted_address'))}")
    level = str(g.get("level", ""))
    flag, explain = judge_level(level)
    icon = {"OK": "✅", "WARN": "⚠️ ", "ERROR": "❌"}[flag]
    print(f"level             : {level}")
    print(f"级别判定          : {icon} [{flag}] {explain}")

    # ---- 3. 坐标 ----
    rule("3. 坐标（两套都给，按底图选用）")
    location = str(g.get("location", ""))
    print(f"location 原始字符串 : {location}")
    print("                      ↑ 注意是「经度,纬度」，经度在前")

    lng_gcj, lat_gcj = (float(x) for x in location.split(","))
    lng_wgs, lat_wgs = gcj02_to_wgs84(lng_gcj, lat_gcj)
    offset = haversine_m(lng_gcj, lat_gcj, lng_wgs, lat_wgs)

    print()
    print(f"  lon_gcj02 / lat_gcj02 : {lng_gcj:.6f} / {lat_gcj:.6f}")
    print("                          └ 高德、腾讯底图用这个")
    print(f"  lon_wgs84 / lat_wgs84 : {lng_wgs:.6f} / {lat_wgs:.6f}")
    print("                          └ OSM、folium 默认底图、GeoJSON、GPS 用这个")
    print(f"  两者相距              : {offset:.1f} m")
    print()
    print(f"  folium 要的是 [纬度, 经度]，即 [{lat_wgs:.6f}, {lng_wgs:.6f}]")

    # ---- 4. 全部行政区划字段 ----
    rule("4. 全部返回字段（一个不漏）")
    labels = {
        "country": "国家",
        "province": "省份",
        "city": "城市",
        "citycode": "城市编码",
        "district": "区县",
        "township": "乡镇街道",
        "street": "街道路名",
        "number": "门牌号",
        "adcode": "行政区划编码",
        "neighborhood": "社区/小区",
        "building": "楼宇",
        "location": "坐标",
        "level": "匹配级别",
        "formatted_address": "标准化地址",
    }
    for k, v in g.items():
        print(f"  {k:<18}({labels.get(k, '?')})  {fmt(v)}")

    # ---- 5. 原始 JSON ----
    rule("5. 原始 JSON（未删减）")
    print(json.dumps(data, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="高德地理编码：中文地址 → 经纬度 + 全部字段",
    )
    parser.add_argument(
        "address",
        nargs="?",
        default="上海市黄浦区南京东路",
        help="要查询的中文地址（默认：上海市黄浦区南京东路）",
    )
    parser.add_argument(
        "--city",
        default=None,
        help="限定城市，支持中文/全拼/citycode/adcode。地址写不全时强烈建议传",
    )
    args = parser.parse_args()

    key = load_key()
    data = geocode(args.address, key, args.city)
    report(args.address, args.city, key, data)


if __name__ == "__main__":
    main()
