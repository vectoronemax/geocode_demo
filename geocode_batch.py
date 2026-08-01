"""高德地理编码 · 批量版。

读一个含地址列的 CSV，逐条转经纬度，输出结果表 + 跑批报告。

    python geocode_batch.py                        # 默认 GCJ-02（高德原样）
    python geocode_batch.py --crs wgs84            # 要叠 GPS / 天地图数据，选这个
    python geocode_batch.py --crs bd09             # 要贴到百度地图上，选这个
    python geocode_batch.py --input xx.csv --address-col 地址 --interval 0.5

============================
批量和单条的区别在哪
============================

单条版关心"这一条查得对不对"，批量版关心另外三件事：

    1. 别把配额烧了 —— 个人 Key 的 QPS 只有 3，连着发必被限流。
       所以每条之间要留间隔，撞到限流还要退避重试。

    2. 别让一条烂数据搞死整批 —— 第 7 行是空地址、第 9 行是"我家楼下那个
       小卖部"。这些必须**标记成"未匹配"继续跑**，不能抛异常，
       更不能 try/except: pass 静默丢掉（那样你永远不知道少了什么）。

    3. 跑完要能回答"这批数据能不能用" —— 光看"成功 10 条"没意义，
       得看这 10 条里有几条是真定位到了、有几条只是给了个市中心点。
       所以报告按 level 分档，不只是计数。

============================
一个必须区分的事
============================

"单条失败"和"整批该停"是两回事：

    地址查不到、地址是空的     → 标记未匹配，继续下一条
    被限流                    → 退避等待，重试这一条
    Key 错了 / 配额烧完了      → **立刻停**，把已完成的存盘再退出

最后一种如果还傻乎乎往下跑，剩下几百条会用同样的错误码全部失败，
既浪费时间又让报告变得没法看。停下来存盘，是止损不是崩溃。
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import requests

# ---------------------------------------------------------------------------
# 复用已有模块
# ---------------------------------------------------------------------------
#
# 坐标转换用第 6 讲那份 coord_transform.py。它已经**并入本项目目录**，
# 不再从 ../scripts/ 导入——因为 Streamlit Cloud 是从仓库根部署的，
# 相对路径 ../scripts 在部署环境里不存在，项目必须自包含才能跑起来。
#
# 代价是这份文件在仓库里有两份（scripts/ 和这里）。改坐标算法要同步两处。

from coord_transform import CRS_NAMES, convert
from geocode_one import (
    INFOCODE_MESSAGES,
    URL_GEOCODE,
    judge_level,
    load_key,
    mask,
)

# ---------------------------------------------------------------------------
# infocode 分档：判据只有一条 —— 重试有没有用
# ---------------------------------------------------------------------------

#: 配额烧完了。重试没用，存盘退出。
QUOTA_CODES = frozenset({"10003", "10010", "10029", "10044", "10045",
                         "40000", "40002", "40003"})

#: 被限速 / 服务端抽风。等一会儿就好，退避重试。
RETRY_CODES = frozenset({"10004", "10014", "10015", "10016",
                         "10019", "10020", "10021", "20003"})

#: Key / 参数 / 权限写错了。重试一万次还是同样的错，存盘退出。
FATAL_CODES = frozenset({"10001", "10002", "10005", "10006", "10007",
                         "10008", "10009", "10011", "10012", "10013",
                         "20000", "20001", "20002"})

#: 表示"这一格没有值"的各种写法。批量数据里空值从来不只有一种长相。
EMPTY_TOKENS = frozenset({
    "", "-", "--", "/", "\\", "无", "暂无", "待定", "待补充", "未知",
    "null", "none", "nan", "n/a", "na", "#n/a", "?", "？",
})

#: 不可见字符：零宽空格、BOM、全角空格。从 Excel 复制粘贴来的数据里很常见。
INVISIBLE = dict.fromkeys(map(ord, "​‌‍﻿\xa0　"), " ")


class BatchAborted(Exception):
    """整批该停了（配额耗尽 / 配置错误）。带上已完成的部分。"""


# ---------------------------------------------------------------------------
# 清洗
# ---------------------------------------------------------------------------


def normalize(raw: object) -> str:
    """把一格地址收拾干净。

    只做**无损**的清理：去不可见字符、去首尾空白、压缩连续空格。
    不做剥括号、不做截断楼层房间号——那些会改变语义，
    应该显式地做并且留痕，不能藏在"清洗"里悄悄发生。
    """
    if raw is None:
        return ""
    text = str(raw).translate(INVISIBLE).strip()
    return " ".join(text.split())


def is_empty(address: str) -> bool:
    """判断是不是"没有地址"。注意占位符也算空。"""
    return address.strip().lower() in EMPTY_TOKENS


# ---------------------------------------------------------------------------
# 单条请求（带退避重试）
# ---------------------------------------------------------------------------


def geocode_once(
    address: str,
    key: str,
    session: requests.Session,
    city: str | None = None,
    max_retry: int = 3,
) -> tuple[dict[str, Any] | None, str]:
    """查一条地址。

    Returns:
        (geocode 字典, 失败原因)。成功时后者为空串；
        失败但可以继续跑下一条时，前者为 None、后者是人话原因。

    Raises:
        BatchAborted: 配额耗尽或配置错误，整批应当停止。
    """
    params = {"key": key, "address": address, "output": "JSON"}
    if city:
        params["city"] = city

    for attempt in range(max_retry + 1):
        # -- 网络层 --
        try:
            resp = session.get(URL_GEOCODE, params=params, timeout=10)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            if attempt < max_retry:
                _backoff(attempt, f"网络异常({type(exc).__name__})")
                continue
            return None, f"网络请求失败：{type(exc).__name__}"
        except ValueError:
            return None, "返回的不是合法 JSON"

        # -- 业务层：高德把失败塞在 HTTP 200 里，只能看 infocode --
        code = data.get("infocode", "")
        if code in QUOTA_CODES:
            raise BatchAborted(
                f"配额耗尽（infocode={code} {INFOCODE_MESSAGES.get(code, '')}）"
            )
        if code in FATAL_CODES:
            raise BatchAborted(
                f"配置错误（infocode={code} {INFOCODE_MESSAGES.get(code, '')}）"
            )
        if code in RETRY_CODES:
            if attempt < max_retry:
                _backoff(attempt, f"限流(infocode={code})")
                continue
            return None, f"重试 {max_retry} 次仍被限流（infocode={code}）"
        if code != "10000":
            return None, f"未知错误码 infocode={code} info={data.get('info', '?')}"

        # -- 结果层 --
        if int(data.get("count", "0")) == 0 or not data.get("geocodes"):
            return None, "高德无匹配结果"

        g = dict(data["geocodes"][0])
        g["_count"] = int(data.get("count", "1"))
        return g, ""

    return None, "重试用尽"


def _backoff(attempt: int, reason: str) -> None:
    """指数退避 + 抖动。抖动是为了避免多个进程同时醒来又一起撞上限流。"""
    wait = min(2 ** attempt + random.random(), 10.0)
    print(f"    ↻ {reason}，等待 {wait:.1f}s 后重试…", file=sys.stderr)
    time.sleep(wait)


# ---------------------------------------------------------------------------
# 跑批
# ---------------------------------------------------------------------------


def run_batch(
    rows: list[dict[str, str]],
    address_col: str,
    key: str,
    crs: str,
    interval: float,
    city: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """逐条处理。

    Returns:
        (结果行列表, 中止原因)。中止原因为空串表示跑完了。
    """
    results: list[dict[str, Any]] = []
    passthrough = [c for c in rows[0] if c != address_col] if rows else []
    session = requests.Session()
    abort = ""
    total = len(rows)

    try:
        for i, row in enumerate(rows, 1):
            address = normalize(row.get(address_col))
            base = {c: row.get(c, "") for c in passthrough}
            base["地址"] = address or normalize(row.get(address_col)) or ""

            # 空地址：连请求都不用发，直接标记。省一次配额。
            if is_empty(address):
                print(f"[{i:>3}/{total}] (空地址) → 未匹配")
                results.append(_make_row(base, crs, None, "地址为空"))
                continue

            print(f"[{i:>3}/{total}] {address[:32]:<32}", end=" ", flush=True)

            g, why = geocode_once(address, key, session, city)

            if g is None:
                print(f"→ 未匹配（{why}）")
                results.append(_make_row(base, crs, None, why))
            else:
                level = str(g.get("level", ""))
                flag, _ = judge_level(level)
                icon = {"OK": "✅", "WARN": "⚠️ ", "ERROR": "❌"}[flag]
                print(f"→ {icon} {level}")
                results.append(_make_row(base, crs, g, ""))

            # 限速：个人 Key 的 QPS 是 3，留足余量
            if i < total:
                time.sleep(interval)
    except BatchAborted as exc:
        # 上面那行进度是 end=" " 打的，中止时先补个换行，
        # 否则中止原因会接在"[ 3/12] 某某路"后面，糊成一行
        print()
        abort = str(exc)
    finally:
        session.close()

    return results, abort


def _make_row(
    base: dict[str, Any],
    crs: str,
    g: dict[str, Any] | None,
    fail_reason: str,
) -> dict[str, Any]:
    """拼一行输出。失败行也照样占一行，字段留空但**绝不丢**。"""
    row = dict(base)
    if g is None:
        row.update({
            "经度": "", "纬度": "", "坐标系": crs,
            "匹配级别": "未匹配", "级别判定": "ERROR",
            "标准地址": "", "候选数": "", "失败原因": fail_reason,
        })
        return row

    lng_gcj, lat_gcj = (float(x) for x in str(g["location"]).split(","))
    lng, lat = convert(lng_gcj, lat_gcj, "gcj02", crs)
    level = str(g.get("level", ""))
    flag, _ = judge_level(level)

    row.update({
        "经度": f"{lng:.6f}",
        "纬度": f"{lat:.6f}",
        "坐标系": crs,
        "匹配级别": level,
        "级别判定": flag,
        "标准地址": g.get("formatted_address") or "",
        "候选数": g.get("_count", 1),
        "失败原因": "",
    })
    return row


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

CRS_LABEL = {
    "gcj02": "GCJ-02（火星坐标，高德原样返回）",
    "wgs84": "WGS-84（GPS 原始坐标）",
    "bd09": "BD-09（百度坐标）",
}

CRS_USE = {
    "gcj02": "高德底图、腾讯地图",
    "wgs84": "GPS 数据、天地图、OpenStreetMap、folium 默认底图、GeoJSON/shapefile",
    "bd09": "百度地图",
}


def report(
    results: list[dict[str, Any]],
    crs: str,
    out_path: Path,
    abort: str,
    elapsed: float,
) -> None:
    total = len(results)
    ok = [r for r in results if r["匹配级别"] != "未匹配"]
    bad = [r for r in results if r["匹配级别"] == "未匹配"]

    print("\n" + "=" * 64)
    print(" 跑批报告")
    print("=" * 64)

    print(f"\n总数     : {total}")
    print(f"成功     : {len(ok)}" + (f"   ({len(ok) / total:.1%})" if total else ""))
    print(f"未匹配   : {len(bad)}" + (f"   ({len(bad) / total:.1%})" if total else ""))
    print(f"耗时     : {elapsed:.1f}s")

    # ---- 各匹配级别 ----
    print("\n── 各匹配级别分布 " + "─" * 44)
    counts = Counter(r["匹配级别"] for r in results)
    tiers = {"OK": [], "WARN": [], "ERROR": []}
    for level, n in counts.items():
        flag = "ERROR" if level == "未匹配" else judge_level(level)[0]
        tiers[flag].append((level, n))

    tier_desc = {
        "OK": ("✅ 精确匹配", "可直接用于点位分析"),
        "WARN": ("⚠️  街道/乡镇级", "误差几百米～几公里，做门牌级分析不够"),
        "ERROR": ("❌ 不可用", "行政区中心点或未匹配，做点位分析必须剔除"),
    }
    for flag in ("OK", "WARN", "ERROR"):
        items = sorted(tiers[flag], key=lambda x: -x[1])
        if not items:
            continue
        title, desc = tier_desc[flag]
        subtotal = sum(n for _, n in items)
        print(f"\n  {title}  小计 {subtotal} 条 —— {desc}")
        for level, n in items:
            print(f"      {level:<10} {n:>3} 条")

    usable = sum(n for _, n in tiers["OK"])
    print(f"\n  真正可用于点位分析的：{usable} / {total}", end="")
    print(f"   ({usable / total:.1%})" if total else "")

    # ---- 失败清单 ----
    print("\n── 未匹配清单 " + "─" * 48)
    if not bad:
        print("  （无）")
    else:
        idcols = [c for c in results[0]
                  if c not in {"地址", "经度", "纬度", "坐标系", "匹配级别",
                               "级别判定", "标准地址", "候选数", "失败原因"}]
        for r in bad:
            ident = " ".join(str(r[c]) for c in idcols[:2]) if idcols else ""
            addr = r["地址"] or "(空)"
            print(f"  {ident:<8} {addr:<24} ← {r['失败原因']}")

    # ---- 假成功提醒 ----
    fake = [r for r in ok if r["级别判定"] == "ERROR"]
    if fake:
        print("\n── ⚠️  注意：以下是「假成功」 " + "─" * 34)
        print("  接口返回 status=1、坐标齐全，但 level 是行政区级别 ——")
        print("  意思是没找到你要的地方，给了个中心点充数。批量分析前必须剔除。")
        for r in fake:
            print(f"  {r['地址']:<24} → {r['匹配级别']:<6} {r['标准地址']}")

    multi = [r for r in ok if str(r.get("候选数", "1")) not in ("1", "")]
    if multi:
        print("\n── ⚠️  一址多点（取了第一个候选）" + "─" * 30)
        for r in multi:
            print(f"  {r['地址']:<24} 命中 {r['候选数']} 个候选")

    # ---- 坐标系 ----
    print("\n── 坐标系 " + "─" * 52)
    print(f"  本次输出：{CRS_LABEL[crs]}")
    print(f"  适用底图：{CRS_USE[crs]}")
    if crs != "wgs84":
        print("\n  💡 要叠 GPS / 天地图数据就选 WGS84 —— 重跑加 --crs wgs84。")
        print(f"     直接拿 {crs.upper()} 的点去叠 WGS-84 数据，会整体偏移几百米，")
        print("     而且图能正常画出来，不会报错，很难发现。")
    else:
        print("\n  ✅ 已转成 WGS-84，可直接叠 GPS 轨迹、天地图、OSM、GeoJSON。")
        print("     注意：若要贴回高德底图，得转回 GCJ-02，否则反向偏移。")

    if abort:
        print("\n" + "!" * 64)
        print(f" 整批提前中止：{abort}")
        print(f" 已完成的 {total} 条已存盘，修好后可从断点续跑。")
        print("!" * 64)

    print(f"\n结果表已写入：{out_path}")


# ---------------------------------------------------------------------------


def pick_address_col(fieldnames: list[str], explicit: str | None) -> str:
    """确定哪一列是地址。"""
    if explicit:
        if explicit not in fieldnames:
            sys.exit(f"CSV 里没有列 {explicit!r}。现有列：{fieldnames}")
        return explicit
    for cand in ("地址", "address", "addr", "详细地址", "地址全称"):
        if cand in fieldnames:
            return cand
    sys.exit(
        f"没能自动认出地址列。现有列：{fieldnames}\n"
        "请用 --address-col 指定，例如：--address-col 详细地址"
    )


def main() -> None:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="高德地理编码批量版：CSV 地址列 → 经纬度 + 匹配级别 + 标准地址",
    )
    parser.add_argument(
        "--input", type=Path,
        default=here.parent / "data" / "raw" / "sample_addresses.csv",
        help="输入 CSV（默认 data/raw/sample_addresses.csv）",
    )
    parser.add_argument("--output", type=Path, default=None,
                        help="输出 CSV（默认写到 data/processed/）")
    parser.add_argument("--address-col", default=None,
                        help="地址列名（默认自动识别「地址」/「address」）")
    parser.add_argument("--crs", default="gcj02", choices=list(CRS_NAMES),
                        help="输出坐标系。要叠 GPS/天地图数据就选 wgs84")
    parser.add_argument("--city", default=None,
                        help="限定城市，减少同名地址误匹配")
    parser.add_argument("--interval", type=float, default=0.4,
                        help="每条之间的间隔秒数（默认 0.4，个人 Key QPS 上限 3）")
    parser.add_argument("--limit", type=int, default=None,
                        help="只跑前 N 条，用于试跑")
    args = parser.parse_args()

    if not args.input.exists():
        sys.exit(f"找不到输入文件：{args.input}")

    # utf-8-sig：这份 CSV 带 BOM。用 utf-8 读，第一列列名会变成 '﻿序号'，
    # 然后 row['序号'] 抛 KeyError，是个很费时间的坑。
    with open(args.input, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    if not rows:
        sys.exit(f"输入文件没有数据行：{args.input}")

    address_col = pick_address_col(fieldnames, args.address_col)
    if args.limit:
        rows = rows[: args.limit]

    out_path = args.output or (
        here.parent / "data" / "processed"
        / f"geocoded_{args.crs}_{date.today():%Y%m%d}.csv"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)

    key = load_key()
    print(f"输入     : {args.input}")
    print(f"地址列   : {address_col}")
    print(f"待处理   : {len(rows)} 条")
    print(f"输出坐标系: {CRS_LABEL[args.crs]}")
    print(f"请求间隔 : {args.interval}s")
    print(f"使用 Key : {mask(key)}")
    print("-" * 64)

    t0 = time.time()
    results, abort = run_batch(
        rows, address_col, key, args.crs, args.interval, args.city
    )
    elapsed = time.time() - t0

    # 先存盘再打报告：即使报告那步出问题，数据也已经落地了
    if results:
        with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(results[0].keys()))
            writer.writeheader()
            writer.writerows(results)

    report(results, args.crs, out_path, abort, elapsed)
    sys.exit(2 if abort else 0)


if __name__ == "__main__":
    main()
