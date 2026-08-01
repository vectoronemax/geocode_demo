# 📍 地址匹配（地理编码）

把中文地址批量转成经纬度。基于高德 Web 服务 API，支持 **GCJ-02 / WGS-84 / BD-09** 三种坐标系输出。

提供三种用法：网页版、命令行批量、命令行单条（教学用，把接口返回的每个字段都打印出来）。

---

## 它解决什么问题

地理编码看着简单——发个请求拿个坐标。真正麻烦的是**批量跑真实数据**时那些"看起来成功了"的情况：

| 情况 | 表现 | 本工具怎么处理 |
|---|---|---|
| Key 错了 / 配额烧完 | **HTTP 200**，body 里才有 `infocode` | 每次都验 `infocode`，分"能重试/该停"两类 |
| 地址查不到 | `status=1`、`count=0` | 标记"未匹配"并写明原因，不静默丢 |
| **地址匹配不精确** | `status=1`、坐标齐全，但 `level` 是"区县" | 按 `level` 分三档，点名"假成功" |
| 地址全国重名 | 「中山路」随便返回一个城市的 | 报告 `候选数`，支持限定城市 |
| 坐标系用错 | 图能画出来，**整体偏几百米** | 输出坐标系可选，地图强制用 WGS-84 |

其中第三条最容易漏：上海所有匹配不上的地址会返回人民广场附近**同一个点**，图照样能画，图是错的。

---

## 快速开始

### 1. 装依赖

```bash
pip install -r requirements.txt
```

### 2. 配 Key

先去[高德控制台](https://console.amap.com/dev/key/app)申请。**「服务平台」必须选「Web服务」**，不是「Web端(JS API)」——两种 Key 长得一模一样但不通用，用错了会返回 `infocode=10009`。

**源码里没有任何地方可以填 Key，也不要试图加一个。** 按用途选一种：

<table>
<tr><th>场景</th><th>做法</th></tr>
<tr><td>网页版（本地）</td><td>

```bash
cp .streamlit/secrets.toml.example .streamlit/secrets.toml
# 编辑 secrets.toml 填入 Key，该文件已被 .gitignore 忽略
```
</td></tr>
<tr><td>网页版（临时）</td><td>直接在页面侧栏的密码框里粘贴，不落盘</td></tr>
<tr><td>网页版（云部署）</td><td>Streamlit Cloud 面板 → Settings → Secrets</td></tr>
<tr><td>命令行</td><td>

```bash
export AMAP_KEY=你的key
```
</td></tr>
</table>

### 3. 跑起来

**网页版**

```bash
streamlit run app.py
```

浏览器打开 `http://localhost:8501`，上传 CSV → 选地址列 → 选坐标系 → 点「开始匹配」。

**命令行批量**

```bash
python geocode_batch.py --crs wgs84
```

默认读 `data/sample_addresses.csv`，写到 `data/processed/`。常用参数：

```bash
python geocode_batch.py \
  --input 你的文件.csv \
  --address-col 详细地址 \
  --crs wgs84 \
  --city 上海 \
  --interval 0.5 \
  --limit 20
```

**命令行单条**（教学用，打印全部返回字段）

```bash
python geocode_one.py "上海市黄浦区南京东路"
python geocode_one.py "南京东路" --city 上海
```

---

## 选哪个坐标系

高德返回的是 **GCJ-02**（火星坐标）。选错了图能正常画出来，只是整体偏几百米，很难发现。

| 你要拿去做什么 | 选 |
|---|---|
| 叠 **GPS 轨迹、天地图**、OpenStreetMap、folium 默认底图、GeoJSON / shapefile | **WGS-84** |
| 贴到高德底图、腾讯地图上 | GCJ-02 |
| 贴到百度地图上 | BD-09 |

> **要叠 GPS / 天地图数据就选 WGS84。**

在上海，GCJ-02 相对 WGS-84 偏约 **480 m**，BD-09 偏约 **905 m**。偏移量随位置变化，不是固定值，也不能用常数纠正。

网页版地图上画的点**固定是 WGS-84**，跟你选的输出坐标系无关——因为底图是 WGS-84 的。导出的 CSV 才用你选的坐标系。

---

## 输出字段

| 列 | 说明 |
|---|---|
| （原表各列） | 原样保留，方便 join 回去 |
| `地址` | 清洗后的地址（去不可见字符、压空格） |
| `经度` / `纬度` | 匹配到的坐标，未匹配则为空 |
| `坐标系` | `gcj02` / `wgs84` / `bd09`，**别删这列**，不然坐标是哪个系全靠猜 |
| `匹配级别` | 高德的 `level`，未匹配时为 `未匹配` |
| `级别判定` | `OK` / `WARN` / `ERROR`，见下 |
| `标准地址` | 高德的 `formatted_address` |
| `候选数` | 命中几个候选，`>1` 说明地址有歧义 |
| `失败原因` | 未匹配的原因，成功时为空 |

**级别判定怎么来的**

| 判定 | `level` 取值 | 含义 |
|---|---|---|
| `OK` | 门牌号、单元号、门址、兴趣点、住宅区、道路交叉路口、热点商圈 | 定位到具体点，可用于点位分析 |
| `WARN` | 道路、村庄、乡镇 | 街道级，误差几百米～几公里 |
| `ERROR` | 国家、省、市、区县、开发区、未知、未匹配 | **等于没匹配上**，返回的是行政区中心点 |

---

## 目录结构

```
geocode_demo/
├── app.py                        # Streamlit 网页版
├── geocode_batch.py              # 命令行批量
├── geocode_one.py                # 命令行单条（教学用）
├── coord_transform.py            # 坐标转换 WGS-84/GCJ-02/BD-09（第6讲，零依赖）
├── requirements.txt
├── README.md
├── .gitignore
├── .streamlit/
│   └── secrets.toml.example      # 复制成 secrets.toml 后填 Key
└── data/
    └── sample_addresses.csv      # 12 条示例，故意含空地址和无效地址
```

`coord_transform.py` 与仓库根的 `scripts/coord_transform.py` 是同一份。这里放一份副本是为了让项目**自包含**——Streamlit Cloud 从仓库根部署，`../scripts` 在部署环境里不一定存在。**改坐标算法要同步两处。**

---

## 部署到 Streamlit Community Cloud

1. 把项目推到 GitHub。**先确认 `.streamlit/secrets.toml` 没被提交**：

   ```bash
   git status --ignored | grep secrets
   ```

   应该看到它在 ignored 里。如果出现在 staged 里，立刻 `git rm --cached`。

2. [share.streamlit.io](https://share.streamlit.io) → New app → 选仓库，主文件填 `app.py`。

3. 面板 **Settings → Secrets**，粘贴：

   ```toml
   AMAP_KEY = "你的key"
   ```

4. 部署。

> ⚠️ 公开分享前想清楚：任何人都能用你的 Key 跑匹配，配额是你的。要么用侧栏输入框让访客自带 Key，要么给应用加访问限制。

---

## 常见问题

**`infocode=10009`** — Key 类型错了。控制台重新建一个，「服务平台」选 **Web服务**。

**`infocode=10001`** — Key 不对或过期。先检查有没有多余的空格、引号、换行。

**`infocode=10003`** — 当日配额用完，次日 0:00 恢复。批量脚本遇到这个会停下来存盘，已完成的部分不会丢。

**`infocode=10004`** — QPS 超限。调大 `--interval`（个人 Key 上限 QPS 3）。

**读 CSV 报 `KeyError: '序号'`** — 文件带 UTF-8 BOM，第一列列名实际是 `'﻿序号'`。用 `encoding="utf-8-sig"` 读。本项目已经处理了。

**匹配率很低** — 先看报告里的级别分布。如果大量落在"区县/市"，通常是地址写得太简略；补上省市区、或用 `--city` 限定城市，能显著改善。

---

## 相关

- [高德地理编码 API 文档](https://lbs.amap.com/api/webservice/guide/api/georegeo)
- [高德错误码表](https://lbs.amap.com/api/webservice/guide/tools/info)
- `../poi_amap_demo/` — POI 采集，含更完整的限速/重试/断点续跑实现
