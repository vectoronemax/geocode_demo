"""高德地址匹配（地理编码）· Streamlit 网页版。

    streamlit run app.py

上传 CSV → 选地址列 → 选输出坐标系 → 开始匹配 → 看表格和地图 → 下载结果。

============================
关于 Key
============================

本文件**没有任何硬编码的 Key**，也不接受在源码里写 Key。两条正规途径：

    1. st.secrets —— 本地建 .streamlit/secrets.toml（已被 .gitignore 忽略），
       部署到 Streamlit Cloud 时在面板的 Secrets 里填。
    2. 页面侧栏的密码框 —— 临时用，不落盘、不进 session 持久化、不打日志。

============================
一个容易踩的地图坑
============================

st.map 底下是 Carto/Mapbox 的底图，**它是 WGS-84 的**。

所以不管你选了哪个输出坐标系，**画到地图上的点必须先转成 WGS-84**，
否则整体偏移几百米——而且图能正常渲染，不报错，肉眼很难发现。

下面的代码里，导出的表用用户选的坐标系，地图另算一份 WGS-84 专用坐标。
这两者是分开的，别合并。
"""

from __future__ import annotations

import io
import time
from datetime import date
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

from coord_transform import CRS_NAMES, convert
from geocode_batch import (
    CRS_LABEL,
    CRS_USE,
    BatchAborted,
    geocode_once,
    is_empty,
    normalize,
)
from geocode_one import judge_level

st.set_page_config(page_title="地址匹配 · 地理编码", page_icon="📍", layout="wide")

#: 级别判定 → 展示用的颜色和文字
TIER_STYLE = {
    "OK": ("#22c55e", "✅ 精确匹配", "可直接用于点位分析"),
    "WARN": ("#f59e0b", "⚠️ 街道/乡镇级", "误差几百米～几公里"),
    "ERROR": ("#ef4444", "❌ 不可用", "行政区中心点或未匹配"),
}

CANDIDATE_COLS = ("地址", "address", "addr", "详细地址", "地址全称", "location")

#: 示例数据。按 __file__ 定位，不依赖当前工作目录——
#: 否则从别的目录 streamlit run 就找不到它了。
SAMPLE_CSV = Path(__file__).resolve().parent / "data" / "sample_addresses.csv"


# ---------------------------------------------------------------------------
# Key
# ---------------------------------------------------------------------------


def resolve_key() -> str:
    """取 Key：st.secrets 优先，否则侧栏密码框。源码里没有任何 Key 常量。"""
    # st.secrets 在没有配置文件时会抛异常，不能直接 .get()
    try:
        secret_key = str(st.secrets.get("AMAP_KEY", "")).strip()
    except Exception:
        secret_key = ""

    if secret_key:
        st.sidebar.success("已从 st.secrets 读取 Key", icon="🔑")
        return secret_key

    st.sidebar.info(
        "没有配置 st.secrets，请在下方临时输入。\n\n"
        "长期使用建议建 `.streamlit/secrets.toml`（已被 .gitignore 忽略）。",
        icon="🔑",
    )
    return st.sidebar.text_input(
        "高德 Web服务 Key",
        type="password",
        help="控制台申请时「服务平台」必须选 Web服务，不是 Web端(JS API)。"
             "输入的 Key 只在本次请求中使用，不写入任何文件。",
        placeholder="粘贴你的 Key",
    ).strip()


# ---------------------------------------------------------------------------
# 读文件
# ---------------------------------------------------------------------------


@st.cache_data(show_spinner=False)
def read_csv(raw: bytes) -> tuple[pd.DataFrame | None, str]:
    """读上传的 CSV，自动试几种中文常见编码。

    Returns:
        (DataFrame, 说明文字)。失败时前者为 None。
    """
    # utf-8-sig 放最前：带 BOM 的文件用 utf-8 读，第一列列名会多个 ﻿，
    # 后面按列名取值就 KeyError，是个很费时间的坑。
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            df = pd.read_csv(io.BytesIO(raw), encoding=enc, dtype=str)
            return df.fillna(""), f"编码 {enc}，{len(df)} 行 × {len(df.columns)} 列"
        except UnicodeDecodeError:
            continue
        except Exception as exc:
            return None, f"解析失败：{exc}"
    return None, "编码识别失败（试过 utf-8-sig / utf-8 / gb18030 / gbk）"


def guess_col(cols: list[str]) -> int:
    """猜哪一列是地址，返回下标。猜不中返回 0。"""
    for cand in CANDIDATE_COLS:
        if cand in cols:
            return cols.index(cand)
    for i, c in enumerate(cols):
        if "地址" in c or "address" in c.lower():
            return i
    return 0


# ---------------------------------------------------------------------------
# 跑批
# ---------------------------------------------------------------------------


def run(
    df: pd.DataFrame,
    address_col: str,
    key: str,
    interval: float,
    city: str | None,
) -> tuple[pd.DataFrame, str]:
    """逐条匹配，带进度条。返回 (原始 GCJ-02 结果表, 中止原因)。

    这里不管坐标系——投影推迟到 project() 里做，见那边的说明。
    """
    total = len(df)
    passthrough = [c for c in df.columns if c != address_col]
    rows: list[dict] = []
    abort = ""

    bar = st.progress(0.0, text="准备中…")
    status = st.empty()
    session = requests.Session()
    t0 = time.time()

    try:
        for i, (_, src) in enumerate(df.iterrows(), 1):
            address = normalize(src.get(address_col))
            row = {c: src.get(c, "") for c in passthrough}
            row["地址"] = address

            if is_empty(address):
                row.update(_blank("地址为空"))
            else:
                g, why = geocode_once(address, key, session, city)
                row.update(_blank(why) if g is None else _filled(g))
                if i < total:
                    time.sleep(interval)   # 限速：个人 Key QPS 上限 3

            rows.append(row)

            done = i / total
            eta = (time.time() - t0) / i * (total - i)
            bar.progress(done, text=f"{i}/{total}　剩余约 {eta:.0f}s")
            status.caption(f"刚处理：{address[:40] or '(空地址)'} → {row['匹配级别']}")

    except BatchAborted as exc:
        abort = str(exc)
    finally:
        session.close()
        bar.empty()
        status.empty()

    return pd.DataFrame(rows), abort


def _blank(why: str) -> dict:
    """未匹配的行。字段留空但**绝不丢这一行**。"""
    return {
        "匹配级别": "未匹配", "级别判定": "ERROR",
        "标准地址": "", "候选数": None, "失败原因": why,
        "_lon_gcj02": None, "_lat_gcj02": None,
    }


def _filled(g: dict) -> dict:
    """匹配上的行。

    这里**只存高德原样返回的 GCJ-02**，不在这里做坐标转换。

    为什么：转换是纯离线计算（coord_transform 只依赖 math），几微秒一个点。
    把它推迟到显示时做，用户改坐标系就能立刻看到新结果，
    不用重新调 API —— 否则 1000 条地址只为换个坐标系就要再烧 1000 次配额。
    """
    lon_gcj, lat_gcj = (float(x) for x in str(g["location"]).split(","))
    level = str(g.get("level", ""))
    return {
        "匹配级别": level, "级别判定": judge_level(level)[0],
        "标准地址": g.get("formatted_address") or "",
        "候选数": g.get("_count", 1), "失败原因": "",
        "_lon_gcj02": lon_gcj, "_lat_gcj02": lat_gcj,
    }


def project(df: pd.DataFrame, crs: str) -> pd.DataFrame:
    """把存下来的 GCJ-02 投到目标坐标系，顺便算一份地图专用的 WGS-84。

    **两套坐标是故意分开的：**
      - 经度/纬度        → 用户选的坐标系，用于导出
      - _lat/_lon_map    → 固定 WGS-84，只给 st.map 用

    st.map 的底图是 WGS-84 的。要是把选了 GCJ-02 的坐标直接喂给它，
    点会整体偏几百米——而且图能正常渲染，不报错，肉眼很难发现。
    """
    out = df.copy()

    def _one(row, dst):
        lon, lat = row["_lon_gcj02"], row["_lat_gcj02"]
        if pd.isna(lon) or pd.isna(lat):
            return pd.Series([None, None])
        return pd.Series([round(v, 6) for v in convert(lon, lat, "gcj02", dst)])

    out[["经度", "纬度"]] = out.apply(lambda r: _one(r, crs), axis=1)
    out[["_lon_map", "_lat_map"]] = out.apply(lambda r: _one(r, "wgs84"), axis=1)
    out["坐标系"] = crs

    # 列序：原表各列 → 地址 → 坐标 → 匹配信息
    tail = ["地址", "经度", "纬度", "坐标系", "匹配级别", "级别判定",
            "标准地址", "候选数", "失败原因"]
    head = [c for c in out.columns if c not in tail and not c.startswith("_")]
    return out[head + tail + [c for c in out.columns if c.startswith("_")]]


# ---------------------------------------------------------------------------
# 界面
# ---------------------------------------------------------------------------

st.title("📍 地址匹配（地理编码）")
st.caption("中文地址 → 经纬度。基于高德 Web 服务 API，支持 GCJ-02 / WGS-84 / BD-09 输出。")

# ---- 侧栏 ----
st.sidebar.header("设置")
api_key = resolve_key()

st.sidebar.divider()
crs = st.sidebar.selectbox(
    "输出坐标系",
    options=list(CRS_NAMES),
    index=list(CRS_NAMES).index("gcj02"),
    format_func=lambda c: CRS_LABEL[c].split("（")[0],
    help="高德原样返回的是 GCJ-02。",
)
st.sidebar.caption(f"**{CRS_LABEL[crs]}**\n\n适用：{CRS_USE[crs]}")
if crs == "wgs84":
    st.sidebar.success("要叠 GPS / 天地图数据，选的就是这个 ✅", icon="🛰️")
else:
    st.sidebar.warning("**要叠 GPS / 天地图数据就选 WGS84。**"
                       f"拿 {crs.upper()} 的点直接叠 WGS-84 数据会整体偏几百米，"
                       "而且图能正常画出来不报错，很难发现。", icon="⚠️")

st.sidebar.divider()
city = st.sidebar.text_input(
    "限定城市（可选）", placeholder="如：上海",
    help="地址写不全时（「中山路」这种全国重名的），不限定城市高德会随便挑一个。",
).strip() or None
interval = st.sidebar.slider(
    "请求间隔（秒）", 0.0, 2.0, 0.4, 0.1,
    help="个人 Key 的 QPS 上限是 3，间隔太小会被限流。",
)

# ---- 主区：上传 ----
uploaded = st.file_uploader("上传 CSV（需含一列中文地址）", type=["csv"])

if uploaded is None:
    st.info("还没有文件。可以先用项目里的示例：`data/sample_addresses.csv`", icon="📄")
    if SAMPLE_CSV.exists():
        demo = pd.read_csv(SAMPLE_CSV, encoding="utf-8-sig", dtype=str)
        with st.expander("看看示例数据长什么样（12 条，含空地址和无效地址）", expanded=True):
            st.dataframe(demo.fillna(""), width="stretch", hide_index=True)
            st.download_button(
                "⬇️ 下载示例 CSV 试试",
                data=SAMPLE_CSV.read_bytes(),
                file_name="sample_addresses.csv",
                mime="text/csv",
            )
    st.stop()

df, note = read_csv(uploaded.getvalue())
if df is None:
    st.error(note)
    st.stop()

st.success(f"已读取：{note}")
cols = list(df.columns)

c1, c2 = st.columns([2, 3])
with c1:
    address_col = st.selectbox("哪一列是地址？", cols, index=guess_col(cols))
with c2:
    n_empty = int(df[address_col].map(lambda v: is_empty(normalize(v))).sum())
    st.metric("待匹配", f"{len(df)} 条",
              delta=f"其中 {n_empty} 条地址为空" if n_empty else "无空地址",
              delta_color="inverse" if n_empty else "normal")

with st.expander("预览前 10 行"):
    st.dataframe(df.head(10), width="stretch", hide_index=True)

# ---- 开始 ----
# 按钮**不设 disabled**：Streamlit 的 text_input 要按回车或失焦才提交，
# 如果按钮跟着 api_key 禁用，用户输完 Key 直奔按钮的第一次点击只会让输入框失焦，
# 得再点一次才生效——像卡了一样。改成永远可点，Key 为空时在这里给提示。
if st.button("开始匹配", type="primary"):
    if not api_key:
        st.error("请先在侧栏填入高德 Key，然后再点一次。", icon="🔑")
    else:
        result, abort = run(df, address_col, api_key, interval, city)
        st.session_state["result"] = result
        st.session_state["abort"] = abort

if not api_key:
    st.caption("提示：侧栏还没填 Key。")

# ---- 结果 ----
# 存在 session_state 里，这样切换下面的筛选不会把结果弄丢
# （Streamlit 每次交互都会从头重跑整个脚本）
if "result" in st.session_state:
    raw: pd.DataFrame = st.session_state["result"]
    abort: str = st.session_state["abort"]

    # 用**当前**侧栏选的坐标系投影。改坐标系立刻生效，不重新调 API。
    used_crs = crs
    result = project(raw, used_crs)

    if abort:
        st.error(f"整批提前中止：{abort}\n\n已完成的 {len(result)} 条仍可下载，"
                 "修好后可以接着跑。", icon="🛑")

    st.divider()
    st.subheader("结果")

    total = len(result)
    ok = int((result["匹配级别"] != "未匹配").sum())
    usable = int((result["级别判定"] == "OK").sum())

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("总数", total)
    m2.metric("成功", ok, f"{ok / total:.0%}" if total else "")
    m3.metric("未匹配", total - ok, f"{(total - ok) / total:.0%}" if total else "",
              delta_color="inverse")
    m4.metric("可用于点位分析", usable, f"{usable / total:.0%}" if total else "",
              help="只算 level 精确到具体点的（门牌号/兴趣点/热点商圈等）")

    # -- 分档统计 --
    st.markdown("**各匹配级别分布**")
    tier_cols = st.columns(3)
    for col, tier in zip(tier_cols, ("OK", "WARN", "ERROR")):
        color, title, desc = TIER_STYLE[tier]
        sub = result[result["级别判定"] == tier]
        with col:
            st.markdown(f"<div style='border-left:4px solid {color};padding-left:10px'>"
                        f"<b>{title}</b> — {len(sub)} 条<br>"
                        f"<small style='opacity:.7'>{desc}</small></div>",
                        unsafe_allow_html=True)
            if len(sub):
                st.dataframe(
                    sub["匹配级别"].value_counts().rename_axis("级别").reset_index(name="条数"),
                    width="stretch", hide_index=True,
                )

    # -- 假成功提醒 --
    fake = result[(result["匹配级别"] != "未匹配") & (result["级别判定"] == "ERROR")]
    if len(fake):
        st.warning(
            f"**{len(fake)} 条是「假成功」** —— 接口返回 status=1、坐标齐全，"
            "但 level 是行政区级别，意思是没找到你要的地方，给了个中心点充数。"
            "做点位分析前必须剔除。", icon="⚠️",
        )
        st.dataframe(fake[["地址", "匹配级别", "标准地址"]],
                     width="stretch", hide_index=True)

    # -- 完整表 --
    st.markdown("**完整结果表**")
    only_bad = st.checkbox("只看未匹配的")
    view = result[result["匹配级别"] == "未匹配"] if only_bad else result
    show_cols = [c for c in view.columns if not c.startswith("_")]
    st.dataframe(
        view[show_cols], width="stretch", hide_index=True,
        column_config={
            "经度": st.column_config.NumberColumn(format="%.6f"),
            "纬度": st.column_config.NumberColumn(format="%.6f"),
        },
    )

    # -- 地图 --
    st.markdown("**地图**")
    pts = result.dropna(subset=["_lat_map", "_lon_map"]).copy()
    if pts.empty:
        st.info("没有可绘制的点（全部未匹配）。")
    else:
        pts["color"] = pts["级别判定"].map(lambda t: TIER_STYLE[t][0])
        st.map(pts, latitude="_lat_map", longitude="_lon_map",
               color="color", size=60)
        st.caption(
            f"🟢 精确匹配　🟠 街道级　🔴 行政区中心点（假成功）　"
            f"｜ 共 {len(pts)} 个点，未匹配的 {total - len(pts)} 条画不出来"
        )
        st.info(
            "**地图上画的点固定是 WGS-84**，和你选的输出坐标系无关 —— "
            "因为底图是 WGS-84 的。你导出的 CSV 用的才是 "
            f"**{CRS_LABEL[used_crs]}**。这两者故意分开算。", icon="🗺️",
        )

    # -- 下载 --
    csv_bytes = result[show_cols].to_csv(index=False).encode("utf-8-sig")
    st.download_button(
        "⬇️ 下载结果 CSV",
        data=csv_bytes,
        file_name=f"geocoded_{used_crs}_{date.today():%Y%m%d}.csv",
        mime="text/csv",
        type="primary",
    )
    st.caption("编码 UTF-8 with BOM，Excel 直接双击打开不会乱码。")
